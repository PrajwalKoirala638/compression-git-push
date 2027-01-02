#!/usr/bin/env python3
# Auto Git Sync (exits on any error; network errors are retried).
#
# 1. Compresses each new or changed PDF, smallest first, with PyMuPDF, then stages it.
#    Unchanged PDFs are ignored.
# 2. Uses the Git index as the "already compressed" marker.
# 3. Stages all other files as they are. Ignore patterns belong in .gitignore.
# 4. Pushes at 100 files, about 1 GB, or 1 hour, whichever comes first.
# 5. Commits before pulling. Retries failed pulls and pushes with a growing wait.
# 6. Compresses a PDF only when it is completely downloaded: no .part file, unchanged for
#    PDF_SETTLE_SECONDS and not seen open in another process.
# 7. Each PDF is compressed whole, signed ones too (the signature stops being valid).
#    The smaller copy replaces the original only if every page passes a health check and
#    its words, pictures, links, comments, form fields, bookmarks and attachments still
#    match. Otherwise the original is uploaded. Slight blurring is not detected.
# 8. A PDF that cannot be opened or has an unreadable page is DELETED (also when Git
#    tracks it), unless DELETE_INVALID_PDFS=false. A PDF that only causes library warnings
#    but can be read is kept and uploaded unchanged. With no memory limit, a PDF that gives a bad compressed
#    copy on every attempt is also DELETED. With a limit (the default) it is kept and not
#    uploaded. Nothing is restored from Git.
# 9. One process runs per repository (no lock file). PDF_WORKERS PDFs are compressed at
#    the same time, each in its own helper process. A PDF that runs out of memory there is
#    tried again alone, with all of the memory.
# 11. A background thread pushes, one commit (at most MAX_BATCH_SIZE files) at a time.
# 12. 1.1.1.1 and 8.8.8.8 are pinged every minute. Without internet, PDFs are still
#     compressed and committed; they are pushed when the connection is back.
# 10. PDF jobs have a memory limit (PDF_MEMORY_LIMIT_MB). PDFs that need more are kept,
#     not uploaded, and listed at every start (saved in .git/auto-sync-memory.json).
# Linux, macOS and Windows. On macOS and Windows there is no memory limit for PDF jobs, and a PDF that fails
# to compress is never deleted.
#
# Files the script uses or changes:
#   your PDFs                 read; replaced by a smaller copy; damaged ones may be deleted
#   other files               read and staged as they are
#   .git/auto-sync-tmp/       scratch copies (input.pdf, output.pdf), removed afterwards
#   .git/auto-sync-memory.json  PDFs that needed more memory
#   .git/auto-sync-blank.json   saved results of the empty-page check
#   .git/index, objects, refs   Git's records of staged files, commits and branches
#   .git/config               your name, email and the SSH address of the remote
#   .git/info/exclude         ignore rules for files too large to upload
#   ~/.ssh                    keys and known_hosts, read only
#
# Works with SHA-1 and SHA-256 repositories (local and remote must use the same one).
# Run: python3 upload.py (Windows: py upload.py)   (no arguments; change settings with environment variables)
# Install: pip install pymupdf psutil paramiko dulwich
# (tested with dulwich 1.2.22; other versions may break the SHA-256 support)
# No external programs are run.
#
# SSH keys (~/.ssh/config is NOT read):
#   SSH_KEY_PATH        private key file, or a folder of keys (default ~/.ssh)
#   SSH_KEY_PASSPHRASE  passphrase of the private key (never printed)
#   SSH_USERNAME        user name when the remote URL has none (default git)
#   SSH_USE_AGENT       true = try the keys in ssh-agent first
# The host name and port come from the remote URL; host keys from ~/.ssh/known_hosts.
# Only SSH is used: an http(s) remote URL is rewritten to SSH and saved.
# Git hooks, commit signing, Git LFS and submodules are not supported.
#
# ================= HOW THE WHOLE SCRIPT WORKS, IN ORDER =================
# 1. Startup: read the settings, take the one-copy lock, open the repository, check the
#    remote, disk space and internet, and report PDFs left over from earlier runs.
# 2. Main loop (run_synchronization): find new and changed files.
# 3. Each ready PDF goes to its own thread (process_pdf): quick check, private copy,
#    full check, compression, verification, replacement of the original and staging.
#    The risky PDF work happens in separate helper processes.
# 4. Other changed and deleted files are staged as they are.
# 5. When the file, size or time limit is reached, the staged files are committed.
# 6. The upload thread (push_in_background) downloads new commits, moves local commits
#    on top of them and pushes one commit at a time, retrying after failures.
# 7. Shutdown (clean_up): stop the threads, print totals and remove scratch files.

import collections  # counting
import filecmp  # byte comparison
import glob  # wildcard file name matching
import importlib.metadata  # package versions
import itertools  # job numbers
import json  # saved list of PDFs that need more memory
import logging  # messages from the libraries
import hashlib  # text fingerprints
import multiprocessing  # worker processes with time limits
import getpass  # user name lookup
import os  # files, paths and environment variables
import platform  # operating system details
import re  # regular expressions
import reprlib  # shortened values for the log
import shutil  # file copying, moving and disk usage
import signal  # handling of stop signals
import socket  # single-instance lock
import sys  # arguments, output streams and exit
import tempfile  # temporary files and folders
import threading  # background log readers
import time  # clock and sleeping
import traceback  # details of unexpected errors
import zlib  # packs the page snapshots used by the visual check
import urllib.parse  # splits remote URLs
from types import SimpleNamespace  # simple object with named attributes

if sys.platform == "win32":
    import ctypes  # Windows system calls
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
else:
    import fcntl  # file locks
    import resource  # memory limit for PDF helper processes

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
        f"upload.py: missing package ({import_error.name}). Run: pip install pymupdf psutil paramiko dulwich"
    )  # explain and stop

# ---------------- Options (environment variable > default) ----------------

OPTION_DEFINITIONS = (  # each entry: name, default, kind, meaning
    (
        "CHECK_BLANK_PAGES_AT_START",
        "true",
        "boolean",
        "true = list new or changed PDFs with empty pages",
    ),
    (
        "GIT_USER_NAME",
        "Prajwal Koirala",
        "text",
        "Name written into commits; saved in .git/config",
    ),
    (
        "GIT_USER_EMAIL",
        "273113883+PrajwalKoirala638@users.noreply.github.com",
        "text",
        "Email written into commits; saved in .git/config",
    ),
    (
        "PDF_WORKERS",
        "auto",
        "text",
        "PDFs compressed at the same time (auto = by CPU cores, CPU load and free memory)",
    ),
    (
        "PING_INTERVAL_SECONDS",
        "60",
        "positive",
        "How often to check for internet",
    ),
    (
        "PDF_MEMORY_LIMIT_MB",
        "auto",
        "text",
        "Memory for one PDF job (auto = 75% of what is free, 0 = no limit)",
    ),
    (
        "REPOSITORY_DIRECTORY",
        "auto",
        "text",
        "Repository to watch (auto = the current directory)",
    ),  # folder to watch
    (
        "CHECK_INTERVAL_SECONDS",
        "30",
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
        "3600",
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
        "true",
        "boolean",
        "true = delete damaged PDFs",
    ),  # deletion switch
    (
        "LOG_LEVEL_NUMBER",
        "2",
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
    ("SSH_USE_AGENT", "true", "boolean", "true = try ssh-agent first"),  # agent switch
    (
        "EXTRA_LOG_FILES",
        "",
        "text",
        "Other log files to merge into this output",
    ),  # extra logs
)  # end of the option table

IS_LINUX = sys.platform.startswith("linux")  # some features exist only there
TESTED_DULWICH_VERSION = "1.2.22"  # the SHA-256 fixes rely on its internals
LEVEL_NUMBERS = {
    "DEBUG": 1,
    "WARN": 3,
    "FATAL": 4,
}  # other level names count as INFO (2)
MEMORY_PATTERN = re.compile(r"memory|alloc", re.IGNORECASE)  # ran short of memory
DAMAGE_PATTERN = re.compile(  # warnings that show a PDF is damaged
    r"zlib error|format error|syntax error|premature end|unexpected eof|corrupt"  # broken content
    r"|cannot find object|broken xref",  # broken structure
    re.IGNORECASE,  # upper and lower case are equal
)  # end of the pattern

script_settings = SimpleNamespace(
    LOG_LEVEL_NUMBER=1
)  # option values, filled at startup

runtime_state = SimpleNamespace(  # values that change while the script runs
    skipped_pdfs={},  # path -> signature of PDFs left alone until they change
    work_directory="",  # private temporary folder
    staging_directory="",  # folder for atomic replacement
    lock_socket=None,  # held while this process runs
    repository=None,  # dulwich repository object
    online=False,  # result of the last internet check
    thread_error=None,  # problem found by a background thread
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
    status_message=None,  # last "where things stand" message
    status_logged=0,  # when it was last printed
    progress_logged=0,  # when the last progress report was printed
    finished=0,  # PDF jobs finished in this run
)  # end of the runtime state


git_lock = threading.RLock()  # one thread at a time uses the repository and totals
shutdown_requested = threading.Event()  # set when the script is shutting down
wake_scheduler = threading.Event()  # a PDF job has finished
wake_pusher = threading.Event()  # there may be something to push
thread_local = threading.local()  # per PDF job: memory failure and solo mode


# Runs the decorated function while holding git_lock, because the Dulwich repository
# must not be used by two threads at once.
# What it does and why: Only one thread at a time may use the Git repository, so
#   others wait their turn here.
# Files used or changed: none directly.
#
# IN DETAIL:
# Wraps a function so that only one thread at a time can use the Git repository. The
# compression threads, the upload thread and the main loop all touch the same
# repository, and changing it from two places at once could damage it. A thread that had
# to wait a second or longer says so in the log.
# Files and resources involved: none directly.
def with_git_lock(target_function):
    #
    # IN DETAIL:
    # This is the wrapper itself: it waits for the repository to be free, reports a long
    # wait, runs the original function and releases the repository afterwards, even if
    # the function failed.
    # Files and resources involved: none directly.
    def run_while_holding_git_lock(*positional_arguments, **keyword_arguments):
        wait_started_at = time.monotonic()
        with git_lock:
            seconds_waited = time.monotonic() - wait_started_at
            if seconds_waited >= 1:
                write_log_message(
                    "DEBUG",
                    f"{target_function.__name__} waited {seconds_waited:.1f}s for the repository",
                )
            return target_function(*positional_arguments, **keyword_arguments)

    return run_while_holding_git_lock


# Raised for problems that make it unsafe or pointless to continue, such as merge
# conflicts, a full disk or an unreachable remote. main() catches it, logs it at FATAL
# level and exits with code 1.
#
# IN DETAIL:
# A problem serious enough that continuing would be unsafe or pointless.
# Files and resources involved: none.
class FatalError(Exception):  # a serious problem that stops the script
    pass  # no extra behaviour needed


# Raised by the signal handler on Ctrl+C or SIGTERM so the script can leave whatever it
# is doing and clean up. It derives from BaseException, so the many "except Exception"
# blocks cannot swallow it.
#
# IN DETAIL:
# Means that you asked the script to stop.
# Files and resources involved: none.
class StopSignal(BaseException):  # raised on Ctrl+C or termination
    pass  # BaseException, so "except Exception" cannot swallow it


# ---------------- Logging ----------------

# Plain-language explanation added to every log message, by the function writing it.
EXPLANATIONS = {
    "with_git_lock": (
        (
            "Wraps a function so that only one thread at a time can use the Git "
            "repository. The compression threads, the upload thread and the main loop all"
            " touch the same repository, and changing it from two places at once could "
            "damage it. A thread that had to wait a second or longer says so in the log."
        ),
        "none directly",
    ),
    "run_while_holding_git_lock": (
        (
            "This is the wrapper itself: it waits for the repository to be free, reports "
            "a long wait, runs the original function and releases the repository "
            "afterwards, even if the function failed."
        ),
        "none directly",
    ),
    "write_log_message": (
        (
            "Prints one log entry with the date, time, level and message, followed by "
            "which function, thread and process wrote it. When the speaker changes, it "
            "adds a plain explanation of what that part of the program does and which "
            "files it touches. Passwords in web addresses are hidden."
        ),
        "none",
    ),
    "hide_secrets": (
        (
            "Replaces the user name, password or token inside a web address with stars, "
            "so that nothing secret is ever printed."
        ),
        "none",
    ),
    "repr_str": (
        ("Shortens a long piece of text, with secrets hidden, for the detailed trace."),
        "none",
    ),
    "repr_bytes": (
        ("Shows small binary values as they are and only the size of large ones."),
        "none",
    ),
    "log_function_call": (
        (
            "Used only at log level 1. Python calls it whenever a function of this script"
            " starts or ends, and it records the values received, the value returned and "
            "the time taken. This helps to find faults but produces a very large amount "
            "of text."
        ),
        "none",
    ),
    "describe_file": (
        (
            "Turns a file location into a short phrase, such as Git's staging list or one"
            " of your PDF documents, so that log lines about files make sense."
        ),
        "none",
    ),
    "log_system_event": (
        (
            "Python reports here every time a file is opened, renamed or deleted, or a "
            "network connection is made, including inside libraries. Changes are shown to"
            " you; ordinary reading stays in the detailed level."
        ),
        "none, it only reports",
    ),
    "emit": (
        (
            "Passes messages from the SSH and Git libraries into this script's log, "
            "showing the repeated configuration messages only once."
        ),
        "none",
    ),
    "start_detailed_logging": (
        ("Switches on the very detailed tracing used at log level 1."),
        "none",
    ),
    "log_server_progress": (
        (
            "Prints the progress text that the Git server sends while commits are being "
            "downloaded or uploaded."
        ),
        "none",
    ),
    "write_decision_message": (
        (
            "Records why a file was accepted, postponed or skipped. A new decision is "
            "shown to you once; the same decision repeated on later checks is moved to "
            "the detailed level so it does not flood the log."
        ),
        "none",
    ),
    "log_step": (
        (
            "Announces which stage a PDF has reached (copying, checking, compressing, "
            "verifying or replacing) and remembers it, so that progress reports can say "
            "how long each stage is taking."
        ),
        "the PDF named in the message",
    ),
    "log_progress": (
        (
            "Every few seconds while PDFs are being worked on, reports how many are "
            "finished, running and waiting, and what each worker is doing."
        ),
        "none",
    ),
    "format_bytes": (
        ("Turns a number of bytes into readable text such as 12.3 MiB."),
        "none",
    ),
    "format_duration": (
        ("Turns a number of seconds into hours, minutes and seconds."),
        "none",
    ),
    "get_available_megabytes": (
        ("Measures the free space of the disk that holds a folder."),
        "reads disk usage",
    ),
    "get_available_memory_megabytes": (
        (
            "Measures the memory that can still be used without swapping. Zero means it "
            "could not be read."
        ),
        "reads system figures",
    ),
    "get_cpu_count": (
        ("Counts the processor cores this script is allowed to use."),
        "reads system figures",
    ),
    "get_free_container_megabytes": (
        (
            "If the script runs inside a container or service with its own memory limit, "
            "finds how much room is left below that limit."
        ),
        "reads Linux control group files",
    ),
    "decide_worker_count": (
        (
            "Chooses how many PDFs to handle at the same time from the processor cores, "
            "how busy they are and how much memory is free. More workers finish sooner "
            "but need more memory. The number is never above eight."
        ),
        "reads system figures",
    ),
    "get_memory_budget_megabytes": (
        (
            "Decides how much memory one PDF job may use. A PDF that is retried on its "
            "own gets the whole allowance instead of a share. Only Linux can enforce "
            "this."
        ),
        "reads system figures",
    ),
    "limit_memory": (
        (
            "Applies the memory allowance to one helper process, so that a huge PDF "
            "cannot freeze the computer."
        ),
        "none",
    ),
    "get_current_time": (
        ("Returns the current time in whole seconds."),
        "none",
    ),
    "get_file_signature": (
        (
            "Notes a file's modification time and size. Comparing two notes shows whether"
            " the file changed while the script was working on it."
        ),
        "reads file details only",
    ),
    "remove_file": (
        ("Deletes one file and does nothing if it is already gone."),
        "DELETES the file it is given",
    ),
    "is_pdf": (
        ("Checks whether a file name ends in .pdf. The content is checked elsewhere."),
        "none",
    ),
    "calculate_checksum": (
        (
            "Turns the repository location into a number, used to name the lock that "
            "stops a second copy of the script."
        ),
        "none",
    ),
    "report_option_error": (
        ("Explains which setting is wrong and stops before any work begins."),
        "none",
    ),
    "apply_options": (
        (
            "Reads every setting from an environment variable, or uses the default, and "
            "rejects values that make no sense."
        ),
        "none",
    ),
    "log_all_options": (
        ("Prints every setting used for this run, its default and what it means."),
        "none",
    ),
    "acknowledge_object": (
        (
            "A correction for the Git library, which otherwise cannot download into "
            "repositories that use the newer SHA-256 identifiers."
        ),
        "none",
    ),
    "write": (
        ("Sends data to the Git server over SSH."),
        "network",
    ),
    "can_read": (
        ("Says whether the Git server has already sent data."),
        "network",
    ),
    "close": (
        ("Closes the SSH channel and connection."),
        "network",
    ),
    "run_command": (
        (
            "Opens the SSH connection and starts the Git program on the server. Only "
            "servers already listed in known_hosts are trusted."
        ),
        "reads SSH keys and known_hosts",
    ),
    "_negotiate_receive_pack_capabilities": (
        (
            "Tells the server that a SHA-256 repository is being uploaded, which the "
            "library does not do by itself."
        ),
        "network",
    ),
    "parse_ssh_url": (
        ("Splits an SSH address into user, server, port and path."),
        "none",
    ),
    "open_remote": (
        ("Prepares a Git connection to the remote repository."),
        "none",
    ),
    "list_remote": (
        (
            "Tests the login and checks that both repositories use the same kind of "
            "identifiers."
        ),
        "network, reads .git",
    ),
    "fetch_remote": (
        (
            "Downloads commits that exist on the remote but not here. Your working files "
            "are not touched by this step."
        ),
        "writes .git",
    ),
    "push_remote": (
        (
            "Uploads one commit to the remote and treats a refusal by the server as a "
            "failure, so that it is retried."
        ),
        "network, writes .git",
    ),
    "stop_if_out_of_memory": (
        ("Makes sure that running out of memory is never mistaken for a damaged PDF."),
        "none",
    ),
    "count_changed_squares": (
        (
            "Compares small grayscale pictures of a page before and after compression, "
            "square by square, to notice text or images that disappeared."
        ),
        "none",
    ),
    "take_inventory": (
        (
            "Lists what a person could miss after compression: words, pictures, drawings,"
            " links, comments, form fields, bookmarks, attachments and the look of each "
            "page."
        ),
        "reads the PDF",
    ),
    "measure_page_bytes": (
        ("Estimates how much of the file each page uses, only for the size report."),
        "reads the PDF",
    ),
    "inspect_pdf_file": (
        (
            "Opens a PDF and reads every page and stored object. The answer is 0 for "
            "good, 1 for damaged, 2 when it could not be checked and 3 for readable but "
            "flawed. Running out of memory never counts as damage."
        ),
        "reads the PDF",
    ),
    "compress_pdf": (
        (
            "Writes a smaller copy of a PDF by reducing very sharp pictures and removing "
            "unused data. The original is not changed by this step."
        ),
        "reads the input copy, writes the output copy",
    ),
    "execute_in_worker": (
        (
            "Runs one job inside a separate helper process and sends the result back. If "
            "the PDF library crashes there, the main script keeps running."
        ),
        "depends on the job",
    ),
    "wait_for_answer": (
        (
            "Waits for a helper process and reports every ten seconds that it is still "
            "working and how much memory it uses."
        ),
        "none",
    ),
    "run_in_worker_process": (
        (
            "Starts a helper process for a PDF or network job, enforces a time limit, "
            "stops the process if needed and reports whether the job succeeded."
        ),
        "depends on the job",
    ),
    "find_private_keys": (
        ("Finds the private SSH key files to offer to the server."),
        "reads the SSH folder",
    ),
    "get_ssh_settings": (
        ("Gathers the SSH settings to hand to a helper process."),
        "none",
    ),
    "get_first_retry_delay": (
        ("Chooses the first pause before a retry."),
        "none",
    ),
    "get_next_retry_delay": (
        ("Doubles the pause after every failure, up to a maximum."),
        "none",
    ),
    "wait_before_retry": (
        (
            "Pauses before trying again. Ctrl+C still works during the pause, and nothing"
            " is lost by waiting."
        ),
        "none",
    ),
    "follow_log_file": (
        ("Copies new lines from another program's log file into this log."),
        "reads that log",
    ),
    "start_following_extra_logs": (
        ("Starts one background reader for each extra log file you asked for."),
        "reads those logs",
    ),
    "log_statistics": (
        (
            "Prints totals since the script started: PDFs made smaller, space saved and "
            "files uploaded."
        ),
        "none",
    ),
    "log_heartbeat_if_due": (
        (
            "Regularly confirms that the script is alive and shows how full the next "
            "batch is."
        ),
        "reads disk usage",
    ),
    "find_repository_root": (
        ("Walks upward from a folder until it finds the folder that contains .git."),
        "reads folder names",
    ),
    "acquire_single_instance_lock": (
        (
            "Makes sure only one copy of this script works on the repository, because two"
            " copies could interfere with each other."
        ),
        "no lock file is created",
    ),
    "enter_repository_root": (
        (
            "Opens the repository and refuses to continue if there is an unresolved "
            "conflict, an unfinished rebase or Git LFS."
        ),
        "reads .git and .gitattributes",
    ),
    "prepare_temporary_directory": (
        (
            "Creates an empty folder for scratch copies and removes leftovers of an "
            "earlier run."
        ),
        "deletes and creates .git/auto-sync-tmp",
    ),
    "get_config_value": (
        ("Reads one value from the Git configuration."),
        "reads Git configuration",
    ),
    "get_upstream_branch": (
        ("Finds the current branch and the remote branch it is pushed to."),
        "reads .git",
    ),
    "count_commits": (
        ("Counts commits that one version has and another does not."),
        "reads .git",
    ),
    "to_ssh_url": (
        ("Rewrites a web address of a repository into the SSH form."),
        "none",
    ),
    "convert_remote_to_ssh": (
        ("Saves the SSH form of the remote address, because only SSH is supported."),
        "writes .git/config",
    ),
    "verify_remote_access": (
        ("Checks the remote settings at startup, so that problems appear immediately."),
        "reads and may write .git/config",
    ),
    "verify_free_disk_space": (
        (
            "Stops the script if the disk is nearly full, because a full disk could "
            "damage files."
        ),
        "reads disk usage",
    ),
    "log_environment_report": (
        (
            "Prints details about the computer, program versions and repository, useful "
            "when something goes wrong."
        ),
        "reads .git",
    ),
    "forget_status": (
        (
            "Throws away the remembered list of changed files after something changed, so"
            " that the next question scans again."
        ),
        "none",
    ),
    "read_status": (
        (
            "Scans the repository for new, changed, deleted and staged files, and "
            "remembers the answer because scanning is slow."
        ),
        "reads the repository",
    ),
    "get_paths_with_status": (
        ("Picks from the scan the files that are in the requested state."),
        "reads the repository",
    ),
    "get_changed_pdfs": (
        ("Lists the PDFs that are new or changed."),
        "reads the repository",
    ),
    "is_tracked": (
        ("Checks whether Git already knows a file."),
        "reads .git/index",
    ),
    "count_staged_files": (
        ("Counts the files waiting for the next commit."),
        "reads .git",
    ),
    "count_staged_bytes": (
        ("Adds up the size of the files waiting for the next commit."),
        "reads file details",
    ),
    "stage_paths": (
        (
            "Records the current state of files, including deletions, for the next "
            "commit, the same as git add."
        ),
        "writes .git",
    ),
    "add_local_ignore_rule": (
        (
            "Tells Git on this computer only to ignore something, without editing your "
            ".gitignore."
        ),
        "writes .git/info/exclude",
    ),
    "exclude_oversized_file": (
        (
            "Marks a file that is too large for GitHub to be ignored, so that it does not"
            " block the upload."
        ),
        "writes .git/info/exclude",
    ),
    "list_open_files": (
        ("Makes one list of every file that any program currently has open."),
        "reads system figures",
    ),
    "is_open_elsewhere": (
        ("Checks whether another program is still using a file."),
        "reads system figures",
    ),
    "is_pdf_finished_downloading": (
        (
            "Decides whether a PDF is safe to work on: it exists, has no .part file, has "
            "not changed recently and no program has it open."
        ),
        "reads file details",
    ),
    "list_pdfs_to_compress": (
        (
            "Chooses the PDFs that are ready now, smallest first, as many as fit in the "
            "batch."
        ),
        "reads the repository",
    ),
    "list_other_changed_files": (
        (
            "Chooses the other changed and deleted files that go into the next commit, "
            "respecting the file count and size limits."
        ),
        "reads the repository",
    ),
    "describe_page_sizes": (
        ("Summarises the page dimensions of a PDF."),
        "none",
    ),
    "validate_pdf_before_opening": (
        (
            "A quick first test: the file must not be empty and must contain a PDF "
            "header."
        ),
        "reads the start of the PDF",
    ),
    "validate_source_pdf": (
        (
            "Runs the full PDF check in a helper process and reports the result in words."
        ),
        "reads the PDF",
    ),
    "handle_invalid_pdf": (
        (
            "Decides what happens to a bad PDF: a proven damaged one is deleted if "
            "deletion is switched on; otherwise it is kept and not uploaded."
        ),
        "may DELETE the PDF",
    ),
    "compare_page_text": (
        (
            "Checks that every page has exactly the same text before and after "
            "compression."
        ),
        "none",
    ),
    "log_page_sizes": (
        ("Reports how much each page shrank or grew."),
        "none",
    ),
    "log_inventory": (
        ("Reports what each page contains before compression."),
        "none",
    ),
    "compare_content": (
        (
            "Checks that nothing was lost or changed by compression. If anything differs,"
            " the original is uploaded instead."
        ),
        "none",
    ),
    "compress_with_retries": (
        (
            "Compresses a PDF and verifies the copy, trying again if needed. The answer "
            "is 0 for a good copy, 1 for bad copies every time, 2 for out of time or "
            "memory and 3 when content would change."
        ),
        "writes the temporary output copy",
    ),
    "flush_to_disk": (
        (
            "Forces data out of memory onto the disk, so that a power failure cannot "
            "leave half a file."
        ),
        "the given file or folder",
    ),
    "replace_original_atomically": (
        (
            "Swaps your PDF for the smaller copy in one step, after comparing the bytes "
            "and confirming the original has not changed."
        ),
        "REPLACES your PDF",
    ),
    "test_compressor": (
        (
            "Before a PDF is blamed and deleted, proves that the compressor itself works."
        ),
        "temporary folder",
    ),
    "compress_blank_pdf": (
        ("Creates and compresses an empty page as that proof."),
        "temporary folder",
    ),
    "compress_and_stage_pdf": (
        ("Gives one PDF its own temporary folder and processes it there."),
        "temporary folder",
    ),
    "process_pdf_in_folder": (
        (
            "Handles one PDF from start to finish: quick check, private copy, full check,"
            " compression, verification, replacement and staging."
        ),
        "may replace or delete the PDF, writes .git",
    ),
    "get_memory_list_path": (
        ("Gives the location of the list of PDFs that need more memory."),
        "none",
    ),
    "load_memory_list": (
        ("Reads that list."),
        "reads .git/auto-sync-memory.json",
    ),
    "save_memory_list": (
        ("Writes that list safely."),
        "writes .git/auto-sync-memory.json",
    ),
    "describe_memory_need": (
        ("Explains how much memory a PDF needs at least and which setting to try."),
        "none",
    ),
    "update_memory_list": (
        ("After a PDF was processed, adds it to the list or removes it."),
        "writes .git/auto-sync-memory.json",
    ),
    "log_memory_list": (
        (
            "At startup, reminds you which PDFs are still not uploaded for lack of "
            "memory."
        ),
        "reads and may write the memory list",
    ),
    "start_blank_worker": (
        ("Prepares a helper process for the empty-page check."),
        "none",
    ),
    "find_blank_pages": (
        ("Draws each page of one PDF and reports the pages that are completely white."),
        "reads the PDF",
    ),
    "scan_for_blank_pages": (
        (
            "At startup, looks for empty pages in new or changed PDFs, which often mean a"
            " broken download. Results are remembered so unchanged files are not checked "
            "again."
        ),
        "reads PDFs, writes .git/auto-sync-blank.json",
    ),
    "report_blank_pages": (
        ("Warns about the empty pages found in one PDF."),
        "none",
    ),
    "save_blank_page_results": (
        ("Saves the results found so far, so an interruption does not lose them."),
        "writes .git/auto-sync-blank.json",
    ),
    "get_batch_figures": (
        (
            "Collects how many files are staged, their size and the time since the last "
            "commit."
        ),
        "reads .git",
    ),
    "is_batch_ready": (
        (
            "Decides whether to commit now. Reaching the file limit, the size limit or "
            "the time limit is enough."
        ),
        "none",
    ),
    "stage_other_changed_files": (
        ("Adds changed files that are not PDFs, and deletions, to the next commit."),
        "writes .git",
    ),
    "ensure_identity": (
        ("Makes sure Git has a name and email for commits, asking you if necessary."),
        "may write .git/config",
    ),
    "get_identity": (
        ("Reads the name and email used in commits."),
        "reads Git configuration",
    ),
    "commit_staged_batch": (
        (
            "Saves the staged files as a commit on this computer. Nothing is uploaded by "
            "this step."
        ),
        "writes .git",
    ),
    "get_tree_files": (
        ("Lists every file recorded in one commit."),
        "reads .git",
    ),
    "replay_commit": (
        (
            "Rebuilds one of your unpushed commits on top of newer remote commits. It "
            "stops if both sides changed the same file differently."
        ),
        "writes .git",
    ),
    "update_working_files": (
        (
            "Brings your folder up to date with incoming commits and refuses to overwrite"
            " anything you have edited but not committed."
        ),
        "changes your files",
    ),
    "rebase_onto_upstream": (
        (
            "Moves your unpushed commits on top of the newest remote commits, which is "
            "what git pull with rebase does."
        ),
        "writes .git and may change your files",
    ),
    "ping_host": (
        ("Tests whether one well-known internet server answers."),
        "network",
    ),
    "check_internet": (
        (
            "Decides whether the internet is available and wakes the upload thread when "
            "it is."
        ),
        "network",
    ),
    "watch_internet": (
        ("Repeats the internet check in the background."),
        "network",
    ),
    "get_oldest_unpushed_commit": (
        ("Finds the next commit to upload and the files it changes."),
        "reads .git",
    ),
    "push_oldest_commit": (
        (
            "Uploads one commit: test the login, download new commits, move your commits "
            "on top of them, then push."
        ),
        "network, writes .git",
    ),
    "push_in_background": (
        (
            "The upload thread. It pushes one commit at a time and waits longer after "
            "each failure, while compression continues."
        ),
        "network, writes .git",
    ),
    "run_guarded": (
        ("Runs a background job and reports any unexpected failure to the main loop."),
        "none",
    ),
    "start_thread": (
        ("Starts a named background thread."),
        "none",
    ),
    "process_pdf": (
        (
            "The work of one compression thread. A PDF that ran out of memory is queued "
            "to be tried again on its own."
        ),
        "the PDF being processed",
    ),
    "start_pdf_jobs": (
        (
            "Removes finished jobs and starts new ones while there is a free worker and "
            "room in the batch."
        ),
        "reads the repository",
    ),
    "stop_background_work": (
        ("Tells all threads and helper processes to stop when the script ends."),
        "none",
    ),
    "run_synchronization": (
        (
            "Performs the startup checks and then repeats the main loop: start PDF jobs, "
            "stage other files, commit when a limit is reached and report status."
        ),
        "everything the script uses",
    ),
    "log_overview": (
        ("A detailed snapshot of workers, queue, batch and unpushed commits."),
        "reads .git",
    ),
    "log_completion_status": (
        (
            "Says in plain words whether anything is still waiting to be compressed, "
            "committed or pushed."
        ),
        "reads the repository",
    ),
    "commit_batch": (
        (
            "Commits the staged batch, wakes the upload thread and restarts the batch "
            "timer."
        ),
        "writes .git",
    ),
    "clean_up": (
        (
            "Runs however the script ends: stops background work, prints final totals and"
            " removes scratch files."
        ),
        "deletes .git/auto-sync-tmp",
    ),
    "raise_stop_signal": (
        ("Turns Ctrl+C or a stop request into an orderly shutdown."),
        "none",
    ),
    "run_script_and_return_exit_code": (
        (
            "The starting point of the program. It runs the script and turns each way of "
            "ending into an exit code."
        ),
        "none",
    ),
    "FatalError": (
        ("A problem serious enough that continuing would be unsafe or pointless."),
        "none",
    ),
    "StopSignal": (
        ("Means that you asked the script to stop."),
        "none",
    ),
}


log_lock = threading.RLock()  # keeps lines from different threads apart


# Prints one log line: local time with milliseconds, level, process id, name of the
# calling function, then the message. Messages below LOG_LEVEL_NUMBER are dropped.
# caller_depth says how many stack frames up the function to be named is. A lock stops
# threads from mixing their lines.
# In more detail: Every message goes through here, so all lines share one layout.
#   Messages below the chosen level are dropped, passwords in web addresses are
#   hidden and the plain-language explanation is added at the end.

last_explained_function = [None]  # whose explanation was printed last


#
# IN DETAIL:
# Prints one log entry with the date, time, level and message, followed by which
# function, thread and process wrote it. When the speaker changes, it adds a plain
# explanation of what that part of the program does and which files it touches.
# Passwords in web addresses are hidden.
# Files and resources involved: none.
def write_log_message(
    log_level_name, log_message, caller_depth=1
):  # print one log entry
    if LEVEL_NUMBERS.get(log_level_name, 2) < script_settings.LOG_LEVEL_NUMBER:
        return
    with log_lock:  # one thread at a time
        function_name = sys._getframe(caller_depth).f_code.co_name
        log_line = (
            f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{log_level_name}] {log_message}"
        )
        source_details = (
            f"    (from {function_name}, {threading.current_thread().name}, "
            f"process {os.getpid()})"
        )
        # Explain once per group of lines: a long run of page by page messages
        # from one function does not need the same paragraph under every line.
        speaker = (function_name, threading.current_thread().name)
        if function_name in EXPLANATIONS and speaker != last_explained_function[0]:
            last_explained_function[0] = speaker
            explanation_text, files_involved = EXPLANATIONS[function_name]
            source_details += f"\n    What is happening: {explanation_text}\n    Files involved: {files_involved}."
        print(hide_secrets(f"{log_line}\n{source_details}"), flush=True)


# ---------------- Detailed logging ----------------

# Small functions called so often that tracing them would bury everything else.
UNTRACED_FUNCTIONS = {
    "describe_file",
    "write_log_message",
    "write_decision_message",
    "log_function_call",
    "log_system_event",
    "hide_secrets",
    "emit",
    "run_while_holding_git_lock",
    "is_pdf",
    "format_bytes",
    "format_duration",
    "get_current_time",
    "stop_if_out_of_memory",
}
# Actions of Python that change files or use the network.
LOGGED_EVENTS = {
    "os.mkdir",
    "os.remove",
    "os.rename",
    "os.rmdir",
    "os.chmod",
    "shutil.copyfile",
    "shutil.copymode",
    "shutil.move",
    "shutil.rmtree",
    "socket.getaddrinfo",
    "socket.connect",
    "socket.bind",
}


# Removes user names, passwords and tokens from web addresses.
# What it does and why: Removes passwords and tokens from web addresses before they
#   are printed.
# Files used or changed: none.
#
# IN DETAIL:
# Replaces the user name, password or token inside a web address with stars, so that
# nothing secret is ever printed.
# Files and resources involved: none.
def hide_secrets(text_content):
    return re.sub(r"(https?://)[^/@\s'\"]+@", r"\1***@", text_content)


# Shortens long values so that one value cannot flood the console.
class ShortRepr(reprlib.Repr):
    #
    # IN DETAIL:
    # Sets the limits that keep long values short in the detailed trace.
    # Files and resources involved: none.
    def __init__(self):
        super().__init__()
        self.maxstring = self.maxother = 200
        self.maxlist = self.maxtuple = self.maxdict = self.maxset = 5

    #
    # IN DETAIL:
    # Shortens a long piece of text, with secrets hidden, for the detailed trace.
    # Files and resources involved: none.
    def repr_str(self, current_value, log_level_name):
        return super().repr_str(hide_secrets(current_value), log_level_name)

    #
    # IN DETAIL:
    # Shows small binary values as they are and only the size of large ones.
    # Files and resources involved: none.
    def repr_bytes(self, current_value, log_level_name):
        return (
            repr(current_value)
            if len(current_value) <= 80
            else f"<{len(current_value)} bytes>"
        )


short_repr = ShortRepr().repr
call_times = threading.local()  # when each running function started, per thread


# Logs every function of this script: the values it was given, what it returned and how
# long it took.
# What it does and why: Records when each function starts and ends, the values it
#   received and how long it took, for troubleshooting.
# Files used or changed: none.
#
# IN DETAIL:
# Used only at log level 1. Python calls it whenever a function of this script starts or
# ends, and it records the values received, the value returned and the time taken. This
# helps to find faults but produces a very large amount of text.
# Files and resources involved: none.
def log_function_call(stack_frame, event_name, returned_value):
    function_code = stack_frame.f_code
    if (
        event_name not in ("call", "return")
        or function_code.co_filename != __file__
        or function_code.co_name in UNTRACED_FUNCTIONS
        or function_code.co_name.startswith("<")
    ):
        return
    try:  # an error here would silently switch the tracing off
        started_at = call_times.__dict__.setdefault("started", {})
        if event_name == "call":
            started_at[id(stack_frame)] = time.monotonic()
            item_names = function_code.co_varnames[
                : function_code.co_argcount + function_code.co_kwonlyargcount
            ]
            shown_values = ", ".join(
                f"{item_name}={short_repr(stack_frame.f_locals.get(item_name))}"
                for item_name in item_names
            )
            log_text = f"started ({shown_values})"
        else:
            seconds_taken = time.monotonic() - started_at.pop(
                id(stack_frame), time.monotonic()
            )
            log_text = f"ended after {seconds_taken:.3f}s, returned {short_repr(returned_value)}"
    except Exception as caught_error:
        log_text = (
            f"{event_name} (values cannot be shown: {type(caught_error).__name__})"
        )
    write_log_message("DEBUG", log_text, caller_depth=2)


# Explains what a file is for, judging by where it is.
#
# IN DETAIL:
# Turns a file location into a short phrase, such as Git's staging list or one of your
# PDF documents, so that log lines about files make sense.
# Files and resources involved: none.
def describe_file(file_path):
    file_path = file_path.replace(os.sep, "/")
    for path_fragment, plain_meaning in (
        ("auto-sync-tmp", "temporary scratch file, removed automatically"),
        ("auto-sync-memory", "list of PDFs that need more memory"),
        ("auto-sync-blank", "saved results of the empty-page check"),
        (".git/objects", "Git's stored file contents and commits"),
        (".git/index", "Git's list of what goes into the next commit"),
        (".git/refs", "Git's pointer to a branch"),
        (".git/", "Git's own settings and records"),
    ):
        if path_fragment in file_path:
            return plain_meaning
    if file_path.lower().endswith(".pdf"):
        return "one of your PDF documents"
    return "a file in or used by your project"


# Logs files that Python code opens, renames or deletes, and network connections,
# including those made inside libraries. Writing, renaming and deleting are shown at
# INFO level; reading only at DEBUG. Files opened inside the PDF library's own C code
# are not seen here; the compression messages describe those.
#
# IN DETAIL:
# Python reports here every time a file is opened, renamed or deleted, or a network
# connection is made, including inside libraries. Changes are shown to you; ordinary
# reading stays in the detailed level.
# Files and resources involved: none, it only reports.
def log_system_event(event_name, positional_arguments):
    if event_name == "open":
        file_path, file_mode = positional_arguments[0], positional_arguments[1] or "r"
        if not isinstance(file_path, (str, bytes)):
            return
        file_path = os.fsdecode(file_path)
        if file_path.endswith((".py", ".pyc", ".so", ".pyd")) or file_path.startswith(
            ("/proc", "/sys")
        ):
            return  # the program's own files and system figures
        is_writing = any(mode_letter in file_mode for mode_letter in "wax+")
        log_level_name = "DEBUG" if not is_writing or ".git" in file_path else "INFO"
        action_name = "OPENING TO WRITE" if is_writing else "OPENING TO READ"
        write_log_message(
            log_level_name, f"{action_name} '{file_path}' ({describe_file(file_path)})"
        )
    elif event_name in LOGGED_EVENTS:
        # the socket object is left out; only the address is of interest
        shown_text = (
            positional_arguments[1:]
            if event_name.startswith(("socket.c", "socket.b"))
            else positional_arguments
        )
        text_content = f"{event_name}: {', '.join(map(repr, shown_text))}"
        log_level_name = "DEBUG"
        if event_name in ("os.remove", "os.rename", "shutil.move", "shutil.copyfile"):
            first_argument = (
                os.fsdecode(shown_text[0])
                if isinstance(shown_text[0], (str, bytes))
                else ""
            )
            text_content += f" ({describe_file(first_argument)})"
            log_level_name = "INFO"
        write_log_message(log_level_name, f"FILE OR NETWORK ACTION {text_content}")


# Sends the messages of Paramiko (SSH) and Dulwich (Git) to the console.
class ConsoleLogHandler(logging.Handler):
    seen = set()

    #
    # IN DETAIL:
    # Passes messages from the SSH and Git libraries into this script's log, showing the
    # repeated configuration messages only once.
    # Files and resources involved: none.
    def emit(self, log_record):
        log_text = f"{log_record.name}: {log_record.getMessage()}"
        # Dulwich repeats the same configuration lines thousands of times: show once
        if log_record.name == "dulwich.config":
            if log_text in self.seen:
                return
            self.seen.add(log_text)
        write_log_message("DEBUG", log_text)


# Turns on the detailed logging in this process. Called in the main process and in
# every helper process.
# In more detail: Only used at level 1. It also captures messages from the SSH and
#   Git libraries and traces every function, which is useful for finding faults but
#   very wordy.
#
# IN DETAIL:
# Switches on the very detailed tracing used at log level 1.
# Files and resources involved: none.
def start_detailed_logging():
    log_handler = ConsoleLogHandler()
    for item_name in ("paramiko", "dulwich"):
        library_logger = logging.getLogger(item_name)
        library_logger.setLevel(logging.DEBUG)
        library_logger.addHandler(log_handler)
    sys.addaudithook(log_system_event)
    threading.setprofile(log_function_call)  # threads started from now on
    sys.setprofile(log_function_call)  # this thread


# Shows the progress messages that the Git server sends during fetch and push.
# What it does and why: Passes on the progress text sent by the Git server during a
#   download or upload.
# Files used or changed: none.
#
# IN DETAIL:
# Prints the progress text that the Git server sends while commits are being downloaded
# or uploaded.
# Files and resources involved: none.
def log_server_progress(raw_data):
    for text_line in raw_data.decode(errors="replace").replace("\r", "\n").splitlines():
        if text_line.strip():
            write_log_message("DEBUG", f"server: {text_line.strip()}")


# Logs, at DEBUG level, why a file was accepted or passed over. It names the function
# that made the decision rather than this helper.
# What it does and why: Explains why a file was accepted for this batch, postponed
#   or skipped.
# Files used or changed: none.
decisions_already_shown = set()  # decisions already printed once


#
# IN DETAIL:
# Records why a file was accepted, postponed or skipped. A new decision is shown to you
# once; the same decision repeated on later checks is moved to the detailed level so it
# does not flood the log.
# Files and resources involved: none.
def write_decision_message(log_text):  # approve and deny messages
    # Ages in seconds change on every check, so digits are ignored when deciding
    # whether this exact decision has been shown before.
    message_without_numbers = re.sub(r"\d+", "", log_text)
    log_level_name = (
        "DEBUG" if message_without_numbers in decisions_already_shown else "INFO"
    )
    decisions_already_shown.add(message_without_numbers)
    write_log_message(
        log_level_name, log_text, caller_depth=2
    )  # name the function that decided


# ---------------- Small helpers ----------------


PROGRESS_SECONDS = 15  # how often to report progress while PDFs are being worked on
current_steps = {}  # worker name -> (path, what it is doing, when that began)


# Says which step a PDF has reached.
# What it does and why: Tells you which stage one PDF has reached, so a long wait
#   can be understood.
# Files used or changed: the PDF named in the message.
#
# IN DETAIL:
# Announces which stage a PDF has reached (copying, checking, compressing, verifying or
# replacing) and remembers it, so that progress reports can say how long each stage is
# taking.
# Files and resources involved: the PDF named in the message.
def log_step(file_path, step_description):
    current_steps[threading.current_thread().name] = (
        file_path,
        step_description,
        time.monotonic(),
    )
    write_log_message("INFO", f"NOW {step_description}: '{file_path}'")


# Every PROGRESS_SECONDS, sums up what the workers are doing and what is still queued.
# What it does and why: Summarises finished, running and queued PDF jobs.
# Files used or changed: none.
#
# IN DETAIL:
# Every few seconds while PDFs are being worked on, reports how many are finished,
# running and waiting, and what each worker is doing.
# Files and resources involved: none.
def log_progress():
    current_time_seconds = time.monotonic()
    if (
        not (active_pdf_jobs or queued_pdf_paths)
        or current_time_seconds - runtime_state.progress_logged < PROGRESS_SECONDS
    ):
        return
    runtime_state.progress_logged = current_time_seconds
    write_log_message(
        "INFO",
        f"Compression is still running. I have finished {runtime_state.finished} PDF(s) "
        f"since I started, I am working on {len(active_pdf_jobs)} right now, and {len(queued_pdf_paths)} "
        "more are waiting in line. I may find more PDFs later.",
    )
    for item_name, (file_path, step_description, step_started_at) in sorted(
        current_steps.copy().items()
    ):
        write_log_message(
            "INFO",
            f"Worker {item_name} has been {step_description} '{file_path}' for "
            f"{format_duration(int(current_time_seconds - step_started_at))}.",
        )


# Turns a byte count into readable text using 1024-based units, for example 1536 becomes
# "1.5 KiB". Plain bytes are shown without a decimal.
# What it does and why: Turns a byte count into readable units.
# Files used or changed: none.
#
# IN DETAIL:
# Turns a number of bytes into readable text such as 12.3 MiB.
# Files and resources involved: none.
def format_bytes(byte_count):  # readable size such as 12.3 MiB
    size_units = ("B", "KiB", "MiB", "GiB", "TiB")  # unit names
    unit_index = 0  # start with bytes
    while byte_count >= 1024 and unit_index < len(size_units) - 1:  # a larger unit fits
        byte_count /= 1024  # convert to that unit
        unit_index += 1  # remember the unit
    if unit_index == 0:  # still plain bytes
        return f"{int(byte_count)} B"  # no decimals
    return f"{byte_count:.1f} {size_units[unit_index]}"  # one decimal


# Turns a number of seconds into text such as 1h05m09s for the log.
# What it does and why: Turns seconds into hours, minutes and seconds.
# Files used or changed: none.
#
# IN DETAIL:
# Turns a number of seconds into hours, minutes and seconds.
# Files and resources involved: none.
def format_duration(total_seconds):  # hours, minutes and seconds
    return f"{total_seconds // 3600}h{total_seconds % 3600 // 60:02d}m{total_seconds % 60:02d}s"  # build the text


# Returns the free disk space, in megabytes, of the filesystem that holds the given
# path.
# What it does and why: Measures free space on a disk.
# Files used or changed: reads disk usage.
#
# IN DETAIL:
# Measures the free space of the disk that holds a folder.
# Files and resources involved: reads disk usage.
def get_available_megabytes(file_path):  # free disk space
    return shutil.disk_usage(file_path).free // (1024 * 1024)  # bytes to megabytes


# Returns the memory that can be used without swapping, or 0 when it cannot be read,
# meaning "unknown".
# What it does and why: Measures memory usable without swapping.
# Files used or changed: reads system figures.
#
# IN DETAIL:
# Measures the memory that can still be used without swapping. Zero means it could not
# be read.
# Files and resources involved: reads system figures.
def get_available_memory_megabytes():  # usable memory, 0 = unknown
    try:
        return psutil.virtual_memory().available // (1024 * 1024)
    except (OSError, psutil.Error):
        return 0


# Number of CPU cores this process may use.
# What it does and why: Counts the CPU cores available to the script.
# Files used or changed: reads system figures.
#
# IN DETAIL:
# Counts the processor cores this script is allowed to use.
# Files and resources involved: reads system figures.
def get_cpu_count():
    if hasattr(os, "sched_getaffinity"):  # Linux
        return len(os.sched_getaffinity(0))
    return os.cpu_count() or 1


# Looks for a cgroup v2 memory limit on the process's own group (containers and systemd
# services use these) and returns how much room is left under it. Returns None when
# there is no limit or it cannot be read. Parent groups and cgroup v1 are not checked.
# In more detail: Containers can have less memory than the whole computer. Reading
#   their limit avoids starting more work than the container can hold.
#
# IN DETAIL:
# If the script runs inside a container or service with its own memory limit, finds how
# much room is left below that limit.
# Files and resources involved: reads Linux control group files.
def get_free_container_megabytes():  # room left under a container limit, or None
    try:  # cgroup v2; "max" means no limit
        with open("/proc/self/cgroup") as group_file:
            control_group = group_file.read().strip().rsplit("::", 1)[-1]
        folder_path = os.path.join("/sys/fs/cgroup", control_group.lstrip("/"))
        with open(os.path.join(folder_path, "memory.max")) as limit_file:
            maximum_allowed = int(limit_file.read())
        with open(os.path.join(folder_path, "memory.current")) as used_file:
            used_amount = int(used_file.read())
    except (OSError, ValueError):
        return None
    return max(maximum_allowed - used_amount, 0) // (1024 * 1024)


# Chooses how many workers to run from this computer's state right now: CPU cores this
# process may use, cores already busy, and free memory (also under a container limit).
# What it does and why: Chooses how many jobs run at once, from CPU cores, current
#   CPU load and free memory; more workers are faster but need more memory.
# Files used or changed: reads system figures only.
#
# IN DETAIL:
# Chooses how many PDFs to handle at the same time from the processor cores, how busy
# they are and how much memory is free. More workers finish sooner but need more memory.
# The number is never above eight.
# Files and resources involved: reads system figures.
def decide_worker_count(job_description, megabytes_per_worker):
    processor_cores = get_cpu_count()
    processor_busy_percent = psutil.cpu_percent(interval=1)  # load over one second
    idle_cores = max(
        1, processor_cores - int(processor_cores * processor_busy_percent / 100)
    )
    free_megabytes = get_available_memory_megabytes()  # 0 = unknown
    container_free_megabytes = get_free_container_megabytes()
    if container_free_megabytes is not None:
        free_megabytes = (
            min(free_megabytes, container_free_megabytes)
            if free_megabytes
            else container_free_megabytes
        )
    workers_that_fit = (
        free_megabytes // megabytes_per_worker
        if free_megabytes or container_free_megabytes is not None
        else 1
    )
    worker_count = max(1, min(idle_cores, workers_that_fit, 8))
    write_log_message(
        "INFO",
        f"Workers for {job_description}: {worker_count}. CPU cores {processor_cores}, {processor_busy_percent:.0f}% busy, "
        f"{idle_cores} free; memory {free_megabytes} MB, enough for {workers_that_fit} at {megabytes_per_worker} MB each",
    )
    return worker_count


# Decides how much extra memory one PDF job may use. A number in PDF_MEMORY_LIMIT_MB is
# used as given (0 means no limit). "auto" takes 75% of the free memory, or of the room
# left in the container if that is smaller. Returns 0 (no limit) if free memory is
# unknown.
# What it does and why: Sets the memory allowance of one PDF job (Linux only).
# Files used or changed: reads system figures.
#
# IN DETAIL:
# Decides how much memory one PDF job may use. A PDF that is retried on its own gets the
# whole allowance instead of a share. Only Linux can enforce this.
# Files and resources involved: reads system figures.
def get_memory_budget_megabytes():  # memory one PDF job may use, 0 = no limit
    if not IS_LINUX:  # the limit cannot be enforced elsewhere
        return 0
    if script_settings.PDF_MEMORY_LIMIT_MB != "auto":
        return int(script_settings.PDF_MEMORY_LIMIT_MB)
    free_megabytes = get_available_memory_megabytes()  # 0 = unknown
    container_free_megabytes = get_free_container_megabytes()
    if container_free_megabytes is not None:
        free_megabytes = (
            min(free_megabytes, container_free_megabytes)
            if free_megabytes
            else container_free_megabytes
        )
    elif not free_megabytes:
        return 0
    # parallel jobs share the memory; a job running alone gets all of it
    memory_share = (
        1 if getattr(thread_local, "solo", False) else script_settings.PDF_WORKERS
    )
    return max(free_megabytes * 3 // 4 // memory_share, 1)


# Runs inside a PDF helper process. Sets RLIMIT_AS to the address space already in use
# plus the given budget, so allocations beyond it fail in this process only. The main
# script and the network jobs are never limited.
# What it does and why: Applies that allowance to a helper process, so it cannot
#   exhaust the computer.
# Files used or changed: none.
#
# IN DETAIL:
# Applies the memory allowance to one helper process, so that a huge PDF cannot freeze
# the computer.
# Files and resources involved: none.
def limit_memory(allowed_megabytes):  # applies to this helper process only
    if sys.platform == "win32" or not allowed_megabytes:
        return
    with open("/proc/self/statm") as size_file:  # address space already in use
        used_amount = int(size_file.read().split()[0]) * resource.getpagesize()
    maximum_allowed = used_amount + allowed_megabytes * 1024 * 1024
    hard_limit = resource.getrlimit(resource.RLIMIT_AS)[1]
    if hard_limit != resource.RLIM_INFINITY:
        maximum_allowed = min(maximum_allowed, hard_limit)
    resource.setrlimit(resource.RLIMIT_AS, (maximum_allowed, hard_limit))


# Returns the current time as whole seconds since 1970.
# In more detail: Whole seconds are precise enough for the age of files and the time
#   between pushes.
#
# IN DETAIL:
# Returns the current time in whole seconds.
# Files and resources involved: none.
def get_current_time():  # seconds since 1970
    return int(time.time())  # whole seconds


# Returns (modification time, size) without following symbolic links, or None if the
# file cannot be read. Comparing two signatures is how the script notices that a file
# changed while it was being worked on.
# What it does and why: Takes a file's time and size, used to notice changes made
#   while it is processed.
# Files used or changed: reads file details only.
#
# IN DETAIL:
# Notes a file's modification time and size. Comparing two notes shows whether the file
# changed while the script was working on it.
# Files and resources involved: reads file details only.
def get_file_signature(file_path):  # (modification time, size), or None
    try:  # the file may be gone
        result_status = os.lstat(file_path)  # do not follow symbolic links
    except OSError:  # it cannot be read
        return None  # report missing
    return int(result_status.st_mtime), result_status.st_size  # time and size


# Deletes a file and does nothing if it is already gone. Other errors, such as missing
# permission, are passed on to the caller.
# What it does and why: Deletes a file if it exists.
# Files used or changed: DELETES the file it is given.
#
# IN DETAIL:
# Deletes one file and does nothing if it is already gone.
# Files and resources involved: DELETES the file it is given.
def remove_file(file_path):  # delete a file if it exists
    try:  # try to delete
        try:
            os.remove(file_path)  # remove the file
        except PermissionError:
            if sys.platform != "win32":
                raise
            os.chmod(file_path, 0o600)  # Windows refuses to delete read-only files
            os.remove(file_path)
    except FileNotFoundError:  # already gone
        pass  # nothing to do


# True when the file name ends in .pdf, in any mix of upper and lower case. Only the
# name is checked here, not the content.
# In more detail: Only the file name is looked at here; whether the content is
#   really a PDF is checked later.
#
# IN DETAIL:
# Checks whether a file name ends in .pdf. The content is checked elsewhere.
# Files and resources involved: none.
def is_pdf(file_path):  # does the name end in .pdf?
    return file_path.lower().endswith(".pdf")  # ignore case


# Calculates the same CRC as the Unix cksum program. It is used to build a short, stable
# name for the single-instance lock from the repository path.
# What it does and why: Builds a stable number used to name the single-instance
#   lock.
# Files used or changed: none.
#
# IN DETAIL:
# Turns the repository location into a number, used to name the lock that stops a second
# copy of the script.
# Files and resources involved: none.
def calculate_checksum(raw_data):  # same number as the Unix "cksum" program
    data_length = len(raw_data)  # number of bytes
    length_bytes = bytearray()  # the length is part of the checksum
    while data_length:  # until every byte of the length is taken
        length_bytes.append(data_length & 0xFF)  # lowest byte first
        data_length >>= 8  # move to the next byte
    checksum_value = 0  # starting value
    for data_byte in raw_data + bytes(length_bytes):  # data followed by its length
        checksum_value ^= data_byte << 24  # mix in the byte
        for _ in range(8):  # once per bit
            polynomial_value = (
                0x04C11DB7 if checksum_value & 0x80000000 else 0
            )  # apply only if the top bit is set
            checksum_value = (
                (checksum_value << 1) ^ polynomial_value
            ) & 0xFFFFFFFF  # keep 32 bits
    return checksum_value ^ 0xFFFFFFFF  # final inversion


# ---------------- Options ----------------


# Explains which environment variable has a bad value, on standard error, and exits with
# code 2.
# In more detail: A wrong setting is reported before any repository file is touched,
#   so nothing needs to be undone.
#
# IN DETAIL:
# Explains which setting is wrong and stops before any work begins.
# Files and resources involved: none.
def report_option_error(log_text):  # show a configuration mistake
    print(
        f"upload.py: {log_text}. Fix that environment variable and run again.",
        file=sys.stderr,
    )  # explain
    sys.exit(2)  # wrong usage


# Reads every entry of OPTION_DEFINITIONS from the environment (or takes its default),
# checks the value according to its kind, converts numbers and switches to int, and
# stores the result on the configuration object.
# What it does and why: Loads each setting from an environment variable or its
#   default and rejects invalid values before any work begins.
# Files used or changed: none.
#
# IN DETAIL:
# Reads every setting from an environment variable, or uses the default, and rejects
# values that make no sense.
# Files and resources involved: none.
def apply_options():  # load and check all settings
    write_log_message(
        "DEBUG",
        "Reading settings. Each one comes from an environment variable if set, otherwise from its default",
    )
    for (
        setting_name,
        default_value,
        value_kind,
        _,
    ) in OPTION_DEFINITIONS:  # every option
        setting_value = os.environ.get(setting_name, default_value)  # environment wins
        if (
            setting_value == "auto" and setting_name == "REPOSITORY_DIRECTORY"
        ):  # not chosen
            setting_value = os.getcwd()  # use the current folder
        if setting_name == "PDF_WORKERS":
            if setting_value == "auto":  # from CPU load and free memory, at most 8
                setting_value = str(decide_worker_count("compression", 1024))
            if not re.fullmatch(r"[1-9][0-9]*", setting_value):
                report_option_error(
                    f"invalid value '{setting_value}' for {setting_name}: expected auto or 1 or more"
                )
            setting_value = int(setting_value)
        if setting_name == "PDF_MEMORY_LIMIT_MB" and not re.fullmatch(
            r"auto|[0-9]+", setting_value
        ):
            report_option_error(
                f"invalid value '{setting_value}' for {setting_name}: expected auto or a whole number"
            )
        if value_kind in ("positive", "number", "level"):  # must be a whole number
            if not re.fullmatch(r"[0-9]+", setting_value):  # digits only
                report_option_error(
                    f"invalid value '{setting_value}' for {setting_name}: expected a whole number"
                )  # stop
            setting_value = int(setting_value)  # convert to a number
            if (value_kind == "positive" and setting_value < 1) or (
                value_kind == "level" and setting_value > 4
            ):  # outside the range
                report_option_error(
                    f"invalid value '{setting_value}' for {setting_name}: out of range"
                )  # stop
        elif value_kind == "boolean":  # on or off
            if setting_value.lower() not in ("true", "false"):  # anything else
                report_option_error(
                    f"invalid value '{setting_value}' for {setting_name}: expected true or false"
                )  # stop
            setting_value = setting_value.lower() == "true"  # convert to True or False
        if (
            setting_name == "PDF_IMAGE_QUALITY" and setting_value > 100
        ):  # JPEG quality ends at 100
            report_option_error(
                f"invalid value '{setting_value}' for {setting_name}: out of range"
            )  # stop
        setattr(script_settings, setting_name, setting_value)  # store the value


# Logs every setting with its current value, its default, whether it came from the
# environment and what it means.
# What it does and why: Lists every setting in use, so you can see why the script
#   behaves as it does.
# Files used or changed: none.
#
# IN DETAIL:
# Prints every setting used for this run, its default and what it means.
# Files and resources involved: none.
def log_all_options():  # show every setting
    write_log_message(
        "INFO", "===== OPTIONS (the settings used for this run) ====="
    )  # heading
    for (
        setting_name,
        default_value,
        _,
        setting_description,
    ) in OPTION_DEFINITIONS:  # every option
        setting_value = getattr(script_settings, setting_name)  # value in use
        if isinstance(setting_value, bool):
            setting_value = str(setting_value).lower()  # shown as true or false
        write_log_message(
            "INFO",
            f"OPTION {setting_name}='{setting_value}' [default '{default_value}'{"; from environment" if setting_name in os.environ else ""}] {setting_description}",
        )  # one line
    write_log_message("INFO", "===== END OF OPTIONS =====")  # closing line


# ---------------- Network work (runs in a worker process) ----------------


# Replacement for a Dulwich 1.2.22 method that only accepts SHA-1 ids. When the server
# confirms it has a commit, this walks that commit's ancestors and stops offering them,
# for SHA-1 and SHA-256 alike.
# In more detail: Without this correction, downloading into a SHA-256 repository
#   would fail inside the Git library.
#
# IN DETAIL:
# A correction for the Git library, which otherwise cannot download into repositories
# that use the newer SHA-256 identifiers.
# Files and resources involved: none.
def acknowledge_object(
    commit_walker, object_id
):  # Dulwich 1.2.22 only accepts SHA-1 ids here
    ancestor_ids = {object_id}
    while commit_walker.heads:
        commit_walker.heads.difference_update(ancestor_ids)
        parent_ids = set()
        for commit_id in ancestor_ids:
            parent_ids.update(commit_walker.parents.get(commit_id) or [])
            commit_walker.parents[commit_id] = None
        if not parent_ids:
            break
        ancestor_ids = parent_ids


ObjectStoreGraphWalker.ack = acknowledge_object  # fix for SHA-256 fetches


# Wraps one Paramiko channel in the small interface Dulwich expects from an SSH
# connection: read, write, can_read, stderr and close.
class SSHConnection:  # what Dulwich reads from and writes to
    #
    # IN DETAIL:
    # Stores an open SSH channel in the form the Git library expects.
    # Files and resources involved: none.
    def __init__(self, network_client, ssh_channel):
        self.client, self.channel = network_client, ssh_channel
        self.stream = ssh_channel.makefile("rb")
        self.read = self.stream.read
        self.stderr = ssh_channel.makefile_stderr("rb")

    #
    # IN DETAIL:
    # Sends data to the Git server over SSH.
    # Files and resources involved: network.
    def write(self, raw_data):
        self.channel.sendall(raw_data)
        return len(raw_data)

    #
    # IN DETAIL:
    # Says whether the Git server has already sent data.
    # Files and resources involved: network.
    def can_read(self):
        return self.channel.recv_ready()

    #
    # IN DETAIL:
    # Closes the SSH channel and connection.
    # Files and resources involved: network.
    def close(self):
        self.channel.close()
        self.client.close()


# Lets Dulwich open SSH connections with Paramiko, so no external ssh program is needed.
# Only host keys listed in the system's known_hosts are trusted.
class ParamikoVendor(dulwich.client.SSHVendor):  # SSH without the ssh program
    #
    # IN DETAIL:
    # Stores the SSH settings for later connections.
    # Files and resources involved: none.
    def __init__(self, ssh_settings):
        self.ssh_settings = ssh_settings

    # Connects to the server with the configured keys (and ssh-agent if enabled), starts
    # the given Git command there and returns the connection.
    #
    # IN DETAIL:
    # Opens the SSH connection and starts the Git program on the server. Only servers
    # already listed in known_hosts are trusted.
    # Files and resources involved: reads SSH keys and known_hosts.
    def run_command(self, host, command, username=None, port=None, **unused):
        network_client = paramiko.SSHClient()
        network_client.load_system_host_keys()  # ~/.ssh/known_hosts; unknown hosts are refused
        private_key_paths = [
            entry_key
            for entry_key in self.ssh_settings["private_keys"]
            if os.path.isfile(entry_key)
        ]
        write_log_message(
            "DEBUG",
            f"Opening an SSH connection to {host}; private keys offered: {private_key_paths or 'none found'}. The server must already be listed in ~/.ssh/known_hosts",
        )
        network_client.connect(
            host,
            port=port or 22,
            username=username or self.ssh_settings["username"],
            key_filename=private_key_paths or None,
            passphrase=os.environ.get("SSH_KEY_PASSPHRASE") or None,
            allow_agent=bool(self.ssh_settings["use_agent"]),
            look_for_keys=False,
            timeout=60,
        )
        network_client.get_transport().set_keepalive(30)
        ssh_channel = network_client.get_transport().open_session()
        ssh_channel.exec_command(
            command if isinstance(command, str) else command.decode()
        )
        return SSHConnection(network_client, ssh_channel)


# Dulwich's SSH Git client with one addition needed for SHA-256 pushes.
class SSHClient(dulwich.client.SSHGitClient):
    object_format_name = "sha1"

    # Adds the object-format=sha256 capability when the repository uses SHA-256, because
    # Dulwich does not announce it itself.
    #
    # IN DETAIL:
    # Tells the server that a SHA-256 repository is being uploaded, which the library
    # does not do by itself.
    # Files and resources involved: network.
    def _negotiate_receive_pack_capabilities(self, server_capabilities):
        capabilities, agent = super()._negotiate_receive_pack_capabilities(
            server_capabilities
        )
        if self.object_format_name == "sha256":  # Dulwich does not announce it
            capabilities.add(b"object-format=sha256")
        return capabilities, agent


# Splits an ssh:// URL or the short user@host:path form into (user, host, port, path).
# Returns None for anything else.
# In more detail: Both common ways of writing an SSH address are understood;
#   anything else is rejected.
#
# IN DETAIL:
# Splits an SSH address into user, server, port and path.
# Files and resources involved: none.
def parse_ssh_url(remote_url):  # (user, host, port, path), or None if it is not SSH
    if remote_url.startswith("ssh://"):
        address_parts = urllib.parse.urlsplit(remote_url)
        file_path = (
            address_parts.path[1:]
            if address_parts.path.startswith("/~")
            else address_parts.path
        )
        return (
            address_parts.username,
            address_parts.hostname,
            address_parts.port,
            file_path,
        )
    address_match = re.fullmatch(r"(?:([^@/]+)@)?([^/:]+):(?!//)(.+)", remote_url)
    return (
        (address_match[1], address_match[2], None, address_match[3])
        if address_match
        else None
    )


# Builds the SSH client for a remote URL and tells it which object format (SHA-1 or
# SHA-256) the local repository uses.
# In more detail: Creates the connection object used by the login test, the download
#   and the upload.
#
# IN DETAIL:
# Prepares a Git connection to the remote repository.
# Files and resources involved: none.
def open_remote(
    git_repository, remote_url, ssh_settings
):  # (client, path on the server)
    user_name, server_host, server_port, file_path = parse_ssh_url(remote_url)
    network_client = SSHClient(
        server_host,
        port=server_port,
        username=user_name,
        vendor=ParamikoVendor(ssh_settings),
    )
    network_client.object_format_name = git_repository.object_format.name
    return network_client, file_path


# Network job: asks the server for its references to prove that login works. Returns
# "mismatch" when the server's object ids have a different length from the local ones,
# meaning the hash formats differ.
# What it does and why: Tests the login and checks that both repositories use the
#   same hash format.
# Files used or changed: reads SSH keys and .git.
#
# IN DETAIL:
# Tests the login and checks that both repositories use the same kind of identifiers.
# Files and resources involved: network, reads .git.
def list_remote(repository_root, remote_url, ssh_settings):  # test the connection
    with Repo(repository_root) as git_repository:
        network_client, file_path = open_remote(
            git_repository, remote_url, ssh_settings
        )
        remote_references = network_client.get_refs(file_path).refs
        local_length = len(git_repository.head())
        if any(
            object_id and len(object_id) != local_length
            for object_id in remote_references.values()
        ):
            return "mismatch"  # one side is SHA-1 and the other SHA-256
        return "ok"


# Network job: downloads the commits of the upstream branch and moves the local tracking
# reference to them. It does not touch your files.
# What it does and why: Downloads new commits from the remote branch without
#   touching your working files.
# Files used or changed: writes Git objects and the tracking reference inside .git.
#
# IN DETAIL:
# Downloads commits that exist on the remote but not here. Your working files are not
# touched by this step.
# Files and resources involved: writes .git.
def fetch_remote(
    repository_root, remote_url, ssh_settings, merge_reference, tracking_reference
):
    with Repo(repository_root) as git_repository:
        network_client, file_path = open_remote(
            git_repository, remote_url, ssh_settings
        )
        write_log_message(
            "DEBUG",
            f"Fetching: asking the server for commits on {merge_reference.decode()} that are not here yet",
        )
        job_result = network_client.fetch(
            file_path,
            git_repository,
            ref_prefix=[merge_reference],
            progress=log_server_progress,
        )
        git_repository.refs[tracking_reference] = job_result.refs[merge_reference]


# Network job: uploads the current commit to the upstream branch. A refusal from the
# server is raised as an error. On success the tracking reference is updated.
# What it does and why: Uploads one commit to the remote repository over SSH.
# Files used or changed: reads Git objects in .git and your SSH keys; updates the
#   tracking reference.
#
# IN DETAIL:
# Uploads one commit to the remote and treats a refusal by the server as a failure, so
# that it is retried.
# Files and resources involved: network, writes .git.
def push_remote(
    repository_root,
    remote_url,
    ssh_settings,
    merge_reference,
    tracking_reference,
    commit_id=None,
):
    with Repo(repository_root) as git_repository:
        network_client, file_path = open_remote(
            git_repository, remote_url, ssh_settings
        )
        commit_id = commit_id or git_repository.head()
        # Dulwich 1.2.22 always writes a SHA-1 pack checksum unless told otherwise
        dulwich.client.DEFAULT_OBJECT_FORMAT = git_repository.object_format
        write_log_message(
            "DEBUG",
            f"Pushing: uploading commit {commit_id.decode()[:7]} to {merge_reference.decode()} ({git_repository.object_format.name})",
        )
        job_result = network_client.send_pack(
            file_path,
            lambda remote_references: {merge_reference: commit_id},
            git_repository.generate_pack_data,
            progress=log_server_progress,
        )
        refusal_reason = (job_result.ref_status or {}).get(merge_reference)
        if refusal_reason:
            raise RuntimeError(f"push rejected: {refusal_reason}")
        git_repository.refs[tracking_reference] = commit_id


# ---------------- PDF work (runs in a worker process) ----------------


# Turns a library message that mentions memory or allocation into MemoryError. This
# matters because a shortage of memory must never be mistaken for a damaged file, which
# could be deleted.
# In more detail: A memory shortage says nothing about the file, so it must never
#   lead to a PDF being treated as damaged.
#
# IN DETAIL:
# Makes sure that running out of memory is never mistaken for a damaged PDF.
# Files and resources involved: none.
def stop_if_out_of_memory(log_text):  # running short proves nothing about the file
    if MEMORY_PATTERN.search(log_text):
        raise MemoryError(log_text)


# The visual check compares how much "ink" (darkness) each small square of a page holds.
INK_TILE = 12  # square size in pixels of the 36 dpi snapshot
INK_MINIMUM = INK_TILE * INK_TILE * 6  # differences below this are compression noise
INK_SHARE = 0.35  # a square may gain or lose at most this share of its ink


# In more detail: Comparing small squares finds missing text or pictures while
#   ignoring the slight noise that compression causes.
#
# IN DETAIL:
# Compares small grayscale pictures of a page before and after compression, square by
# square, to notice text or images that disappeared.
# Files and resources involved: none.
def count_changed_squares(
    previous_version, updated_version
):  # old and new are (width, compressed gray pixels)
    if previous_version[0] != updated_version[0]:
        return 1
    if previous_version[1] == updated_version[1]:
        return 0  # identical: skip the slow pixel loop
    image_width = previous_version[0]
    pixel_data = [
        zlib.decompress(previous_version[1]),
        zlib.decompress(updated_version[1]),
    ]
    if len(pixel_data[0]) != len(pixel_data[1]):
        return 1
    image_height = len(pixel_data[0]) // image_width
    changed_items = 0
    # Look at the page in small squares and measure how much dark ink each one holds
    # before and after.
    for row_start in range(0, image_height, INK_TILE):
        for column_start in range(0, image_width, INK_TILE):
            ink_amounts = []
            for raw_data in pixel_data:
                total_amount = 0
                for pixel_row in range(
                    row_start, min(row_start + INK_TILE, image_height)
                ):
                    path_fragment = raw_data[
                        pixel_row * image_width
                        + column_start : pixel_row * image_width
                        + min(column_start + INK_TILE, image_width)
                    ]
                    total_amount += 255 * len(path_fragment) - sum(path_fragment)
                ink_amounts.append(total_amount)
            if abs(ink_amounts[0] - ink_amounts[1]) > max(
                INK_MINIMUM, INK_SHARE * max(ink_amounts)
            ):
                changed_items += 1
    return changed_items


# Records what is in a PDF: main properties, bookmarks and attachments; and for every
# page its words, pictures with position and pixel size, number of drawings, links,
# comments, form fields and a tiny grayscale snapshot. Text inside scanned pictures is
# not read.
# What it does and why: Records what a PDF contains, to compare before and after
#   compression.
# Files used or changed: reads the PDF copy.
#
# IN DETAIL:
# Lists what a person could miss after compression: words, pictures, drawings, links,
# comments, form fields, bookmarks, attachments and the look of each page.
# Files and resources involved: reads the PDF.
def take_inventory(pdf_document):  # everything a person could miss after compression
    attached_files = []
    for item_name in pdf_document.embfile_names():
        raw_data = pdf_document.embfile_get(item_name)
        attached_files.append(
            (item_name, len(raw_data), hashlib.sha256(raw_data).hexdigest())
        )
    whole_document = {
        "title and other properties": {
            entry_key: current_value
            for entry_key, current_value in pdf_document.metadata.items()
            if current_value
            and entry_key in ("title", "author", "subject", "keywords", "creationDate")
        },
        "bookmarks": [
            (log_level_name, bookmark_title, pdf_page)
            for log_level_name, bookmark_title, pdf_page in pdf_document.get_toc()
        ],
        "attached files": attached_files,
    }
    page_details = []
    for pdf_page in pdf_document:
        page_snapshot = pdf_page.get_pixmap(dpi=36, colorspace=pymupdf.csGRAY)
        page_pictures = []
        for page_image in pdf_page.get_image_info():
            picture_box = pymupdf.Rect(page_image["bbox"])
            page_pictures.append(
                (
                    tuple(round(coordinate) for coordinate in picture_box),
                    page_image["width"],
                    page_image["height"],
                )
            )
        page_details.append(
            {
                "words": dict(
                    collections.Counter(
                        word_entry[4] for word_entry in pdf_page.get_text("words")
                    )
                ),
                "pictures": sorted(page_pictures),
                "drawings": len(pdf_page.get_cdrawings()),
                "links": sorted(
                    str(
                        (
                            page_link.get("uri"),
                            page_link.get("page"),
                            page_link.get("file"),
                        )
                    )
                    for page_link in pdf_page.get_links()
                ),
                "comments": sorted(
                    str((form_annotation.type[1], form_annotation.info.get("content")))
                    for form_annotation in pdf_page.annots()
                ),
                "form fields": sorted(
                    str((form_widget.field_name, form_widget.field_value))
                    for form_widget in pdf_page.widgets()
                ),
                "look": (page_snapshot.width, zlib.compress(page_snapshot.samples)),
            }
        )
    return {"document": whole_document, "pages": page_details}


# Estimates how much of the file each page uses, by adding up the stored data of every
# object the page refers to. Data shared by several pages is divided equally between
# them. Used only for the log.
# What it does and why: Estimates how much space each page uses.
# Files used or changed: reads the PDF copy.
#
# IN DETAIL:
# Estimates how much of the file each page uses, only for the size report.
# Files and resources involved: reads the PDF.
def measure_page_bytes(pdf_document):  # per page: (stored bytes, image bytes, images)
    # A page's size is the stored data it uses: drawing instructions, images, fonts.
    # Data shared by several pages is divided equally between them.
    referenced_objects, usage_counts, page_details = {}, collections.Counter(), []
    for pdf_page in pdf_document:
        image_numbers = {
            image_entry[0] for image_entry in pdf_page.get_images(full=True)
        }
        mask_numbers = {
            image_entry[1]
            for image_entry in pdf_page.get_images(full=True)
            if image_entry[1]
        }
        pending_items = [pdf_page.xref, *image_numbers, *mask_numbers]
        pending_items += [font_entry[0] for font_entry in pdf_page.get_fonts(full=True)]
        pending_items += [form_entry[0] for form_entry in pdf_page.get_xobjects()]
        objects_used_by_page = set()
        while pending_items:  # follow every reference, but never into another page
            object_number = pending_items.pop()
            if object_number <= 0 or object_number in objects_used_by_page:
                continue
            if object_number != pdf_page.xref and pdf_document.xref_get_key(
                object_number, "Type"
            )[1] in (
                "/Page",
                "/Pages",
            ):
                continue
            objects_used_by_page.add(object_number)
            if object_number not in referenced_objects:
                object_source_text = pdf_document.xref_object(
                    object_number, compressed=True
                )
                object_source_text = re.sub(r"/Parent \d+ 0 R", "", object_source_text)
                referenced_objects[object_number] = [
                    int(reference_text)
                    for reference_text in re.findall(r"(\d+) 0 R", object_source_text)
                ]
            pending_items += referenced_objects[object_number]
        usage_counts.update(objects_used_by_page)
        page_details.append(
            (objects_used_by_page, image_numbers | mask_numbers, len(image_numbers))
        )
    stream_lengths = {
        stored_object_number: (
            len(pdf_document.xref_stream_raw(stored_object_number))
            if pdf_document.xref_is_stream(stored_object_number)
            else 0
        )
        for stored_object_number in usage_counts
    }
    return [
        (
            round(
                sum(
                    stream_lengths[stored_object_number]
                    / usage_counts[stored_object_number]
                    for stored_object_number in objects_used_by_page
                )
            ),
            round(
                sum(
                    stream_lengths[stored_object_number]
                    / usage_counts[stored_object_number]
                    for stored_object_number in image_numbers
                    if stored_object_number in usage_counts
                )
            ),
            item_count,
        )
        for objects_used_by_page, image_numbers, item_count in page_details
    ]


# Health check run in a helper process. It opens the PDF, checks each page and then
# decodes every internal stream. verdict is 0 for good, 1 for damaged and 2 for "could
# not be checked" (for example password protected). Only a damaged verdict can lead to
# deletion. For a good file it also returns the inventory and page sizes.
# What it does and why: Checks that a PDF opens, every page parses and stored data
#   decodes, so damaged files are not uploaded.
# Files used or changed: reads a private copy or the compressed copy; changes
#   nothing.
#
# IN DETAIL:
# Opens a PDF and reads every page and stored object. The answer is 0 for good, 1 for
# damaged, 2 when it could not be checked and 3 for readable but flawed. Running out of
# memory never counts as damage.
# Files and resources involved: reads the PDF.
def inspect_pdf_file(
    file_path, log_label=None
):  # verdict: 0 = valid, 1 = damaged, 2 = unchecked
    job_result = {
        "verdict": 2,
        "reason": "",
        "sizes": [],
        "text": [],
        "signed": False,
        "bytes": [],  # per page: (stored bytes, image bytes, image count)
    }  # default answer
    log_label = log_label or file_path  # name shown in the log
    write_log_message(
        "DEBUG",
        f"Checking '{log_label}': can it be opened, does every page parse, can all stored data be decoded",
    )
    pymupdf.TOOLS.mupdf_display_errors(False)  # do not print library errors
    pymupdf.TOOLS.reset_mupdf_warnings()  # start with no warnings
    try:  # opening may fail
        pdf_document = pymupdf.open(file_path, filetype="pdf")  # open as a PDF
    except pymupdf.FileDataError as caught_error:  # not readable as a PDF
        stop_if_out_of_memory(
            f"{caught_error} {pymupdf.TOOLS.mupdf_warnings(reset=False)}"
        )
        job_result.update(
            verdict=1, reason=f"cannot be opened: {caught_error}"
        )  # damaged
        return job_result  # done
    with pdf_document:  # close it afterwards
        if pdf_document.needs_pass:  # password protected
            job_result["reason"] = "password protected"  # cannot be checked
            return job_result  # keep the file
        collected_warnings = [pymupdf.TOOLS.mupdf_warnings()]  # warnings from opening
        first_error = ""  # why the first bad page is bad
        total_amount = pdf_document.page_count
        # Read every page, even after finding a bad one, so that the log lists all
        # problem pages.
        for page_number in range(total_amount):  # every page, even after a bad one
            found_problems = []
            try:
                pdf_page = pdf_document[page_number]
                size_in_bytes = (
                    round(pdf_page.rect.width),
                    round(pdf_page.rect.height),
                )
                pdf_page.get_displaylist()  # parse the page content
                text_content = "".join(
                    pdf_page.get_text().split()
                )  # ignore spaces and line breaks
                content_streams = set(pdf_page.get_contents())
                content_streams.update(
                    page_image[0] for page_image in pdf_page.get_images(full=True)
                )
                for (
                    page_object_number
                ) in content_streams:  # decode this page's own data
                    pdf_document.xref_stream(page_object_number)
                job_result["sizes"].append(size_in_bytes)
                job_result["text"].append(
                    (
                        len(text_content),
                        hashlib.sha256(
                            text_content.encode("utf-8", "replace")
                        ).digest(),
                    )
                )  # character count and fingerprint
            except MemoryError:  # out of memory proves nothing
                raise
            except Exception as caught_error:
                stop_if_out_of_memory(str(caught_error))
                found_problems.append(str(caught_error))
                first_error = first_error or f"page {page_number + 1}: {caught_error}"
            library_warnings = pymupdf.TOOLS.mupdf_warnings()  # also clears them
            stop_if_out_of_memory(library_warnings)
            collected_warnings.append(library_warnings)
            if DAMAGE_PATTERN.search(library_warnings):
                found_problems.append(
                    "; ".join(dict.fromkeys(library_warnings.splitlines()))
                )
            page_location = f"'{log_label}' page {page_number + 1}/{total_amount}"
            if found_problems:
                # an exception means unreadable; warnings alone mean MuPDF carried on
                word_entry = (
                    "BAD "
                    if first_error.startswith(f"page {page_number + 1}:")
                    else "FLAWED"
                )
                write_log_message(
                    "WARN",
                    f"PAGE {word_entry} {page_location}: {'; '.join(found_problems)}",
                )
            else:
                extra_note = (
                    f" (harmless warnings: {'; '.join(library_warnings.splitlines())})"
                    if library_warnings
                    else ""
                )
                write_log_message(
                    "INFO",
                    f"PAGE GOOD {page_location}: opens and parses, {size_in_bytes[0]}x{size_in_bytes[1]} pt, {len(text_content)} text characters{extra_note}",
                )
        if first_error:
            job_result.update(verdict=1, reason=f"unreadable content: {first_error}")
            return job_result
        write_log_message(
            "DEBUG",
            f"All pages read; now decoding all {pdf_document.xref_length() - 1} internal objects of '{log_label}' (fonts, images, etc.)",
        )
        try:
            for object_number in range(1, pdf_document.xref_length()):  # every object
                if pdf_document.xref_is_stream(object_number):  # it holds data
                    pdf_document.xref_stream(object_number)  # decode the data
        except MemoryError:
            raise
        except Exception as caught_error:  # the content is broken
            stop_if_out_of_memory(str(caught_error))
            job_result.update(verdict=1, reason=f"unreadable content: {caught_error}")
            return job_result
        job_result["signed"] = (
            pdf_document.get_sigflags() > 0
        )  # has a digital signature
        collected_warnings.append(
            pymupdf.TOOLS.mupdf_warnings()
        )  # from the object check
        library_warnings = "\n".join(
            filter(None, collected_warnings)
        )  # everything noticed
        stop_if_out_of_memory(library_warnings)
        write_log_message(
            "DEBUG",
            f"PDF library warnings for '{log_label}': {library_warnings or 'none'}",
        )
        if not job_result["sizes"]:  # nothing to show at all
            job_result.update(verdict=1, reason="no pages")  # damaged
        elif pdf_document.is_repaired or DAMAGE_PATTERN.search(library_warnings):
            # MuPDF reported problems but could still read every page. That is not
            # enough to delete a file: it is kept and uploaded unchanged (verdict 3).
            failure_reason = "; ".join(dict.fromkeys(library_warnings.splitlines()))
            job_result.update(
                verdict=3, reason=failure_reason or "the structure had to be repaired"
            )
            # which pages show nothing at all (every pixel white or nearly white)?
            job_result["blank"] = [
                pdf_page.number + 1
                for pdf_page in pdf_document
                if min(pdf_page.get_pixmap(dpi=36, colorspace=pymupdf.csGRAY).samples)
                > 250
            ]
        else:  # nothing wrong
            job_result["verdict"] = 0  # valid
            try:  # a failure here never marks the file as damaged
                job_result["content"] = take_inventory(pdf_document)
            except MemoryError:
                raise
            except Exception as caught_error:
                stop_if_out_of_memory(str(caught_error))
                write_log_message(
                    "WARN",
                    f"Could not list the contents of '{log_label}': {caught_error}",
                )
            try:  # only for the log, so a failure changes nothing
                job_result["bytes"] = measure_page_bytes(pdf_document)
            except MemoryError:
                raise
            except Exception as caught_error:
                write_log_message(
                    "DEBUG",
                    f"Could not measure page sizes of '{log_label}': {caught_error}",
                )
    return job_result  # hand back the findings


BITONAL_IMAGE_DPI = 200  # target for black-and-white scans (0 = leave them alone)


# Writes a smaller copy of the whole PDF: color and gray pictures above the target
# resolution plus 10% are downsampled, very sharp black-and-white scans are reduced to
# BITONAL_IMAGE_DPI, fonts are left as they are and the file is saved with
# unused objects dropped. The source file is not changed. Known limit: a picture shared
# by several pages can be downsampled more than once.
# What it does and why: Makes a smaller copy by downsampling sharp pictures and
#   removing unused data.
# Files used or changed: reads input.pdf and writes output.pdf in .git/auto-sync-
#   tmp; your original is not touched.
#
# IN DETAIL:
# Writes a smaller copy of a PDF by reducing very sharp pictures and removing unused
# data. The original is not changed by this step.
# Files and resources involved: reads the input copy, writes the output copy.
def compress_pdf(source_path, output_path, dots_per_inch, image_quality):  # whole file
    with pymupdf.open(source_path, filetype="pdf") as pdf_document:  # open the source
        resolution_threshold = (
            dots_per_inch + dots_per_inch // 10
        )  # 10% above the target
        write_log_message(
            "DEBUG",
            f"Step 1/3: shrinking color and gray images sharper than {resolution_threshold} dpi down to {dots_per_inch} dpi, JPEG quality {image_quality}",
        )
        pdf_document.rewrite_images(
            dpi_threshold=resolution_threshold,
            dpi_target=dots_per_inch,
            quality=image_quality,
            bitonal=False,
        )  # shrink color and gray images
        write_log_message(
            "DEBUG", "Step 2/3: shrinking very sharp black-and-white scans"
        )
        if BITONAL_IMAGE_DPI:  # second pass for 1-bit images only
            pdf_document.rewrite_images(
                dpi_threshold=BITONAL_IMAGE_DPI + BITONAL_IMAGE_DPI // 10,
                dpi_target=BITONAL_IMAGE_DPI,
                color=False,
                gray=False,
                bitonal=True,
            )  # shrink very sharp black-and-white scans
        # Fonts are deliberately NOT trimmed (subset_fonts): that can leave the words
        # in place while the letters are no longer drawn, which gives empty pages.
        write_log_message(
            "DEBUG",
            "Step 3/3: saving a new copy without unused data, with everything deflated",
        )
        pdf_document.save(
            output_path,
            garbage=4,
            deflate=True,
            deflate_images=True,
            deflate_fonts=True,
            use_objstms=1,
        )  # drop unused data and deflate
        write_log_message(
            "DEBUG",
            f"Compressed copy written: {format_bytes(os.path.getsize(output_path))}",
        )


# ---------------- Worker processes ----------------


# Entry point of every helper process. Applies the memory limit, runs the requested
# function and sends back ("ok", result), ("error", reason) or ("killed", reason) when
# memory ran out.
# What it does and why: Runs one job in a separate process, so a crash or hang
#   cannot stop the main script.
# Files used or changed: whatever that job uses.
#
# IN DETAIL:
# Runs one job inside a separate helper process and sends the result back. If the PDF
# library crashes there, the main script keeps running.
# Files and resources involved: depends on the job.
def execute_in_worker(
    result_pipe, target_function, positional_arguments, log_level, memory_megabytes
):  # runs inside the worker
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # the main process handles Ctrl+C
    script_settings.LOG_LEVEL_NUMBER = log_level  # same level as the main process
    sys.stdout.reconfigure(errors="backslashreplace")  # odd names must not crash
    if log_level == 1:
        start_detailed_logging()
    elif log_level == 2:
        sys.addaudithook(log_system_event)
    write_log_message(
        "DEBUG",
        f"Helper process started to run {target_function.__name__} (a separate process, so a crash or hang cannot stop the main script)",
    )  # announce
    try:  # report every outcome
        limit_memory(memory_megabytes)
        result_pipe.send(
            ("ok", target_function(*positional_arguments))
        )  # send the result
    except MemoryError:  # ran out of memory
        result_pipe.send(("killed", "out of memory"))  # not the file's proven fault
    except Exception as caught_error:  # the job failed
        if MEMORY_PATTERN.search(str(caught_error)):  # library ran out
            result_pipe.send(("killed", f"out of memory: {caught_error}"))
            return
        result_pipe.send(
            ("error", f"{type(caught_error).__name__}: {caught_error}")
        )  # send the reason
        write_log_message(
            "DEBUG",
            f"The helper process hit an error. Technical details:\n{traceback.format_exc()}",
        )
    finally:  # in every case
        result_pipe.close()  # close the pipe


# Waits for the answer of a helper process and reports every 10 seconds that it is still
# working and how much memory it uses. Returns False when the time limit is reached.
# What it does and why: Waits for a helper process and reports that it is still
#   working.
# Files used or changed: none.
#
# IN DETAIL:
# Waits for a helper process and reports every ten seconds that it is still working and
# how much memory it uses.
# Files and resources involved: none.
def wait_for_answer(log_label, receiving_pipe, worker_process, timeout_seconds):
    started_at = time.monotonic()
    while True:
        column_start = timeout_seconds - (time.monotonic() - started_at)
        if column_start <= 0:
            return False
        if receiving_pipe.poll(min(10, column_start)):
            return True
        try:
            memory_amount = format_bytes(
                psutil.Process(worker_process.pid).memory_info().rss
            )
        except psutil.Error:
            memory_amount = "unknown"
        write_log_message(
            "INFO",
            f"[{log_label}] still working after {int(time.monotonic() - started_at)}s "
            f"(process {worker_process.pid}, memory in use: {memory_amount})",
        )


# Runs a function in a fresh process with a time limit, so a crash or hang in a library
# cannot take down the script. Returns (status, value), where status is ok, error,
# killed or timeout. PDF jobs also get a memory limit, and a memory failure is
# remembered for the report.
# What it does and why: Starts a helper process, enforces its time limit and
#   collects the result.
# Files used or changed: whatever that job uses.
#
# IN DETAIL:
# Starts a helper process for a PDF or network job, enforces a time limit, stops the
# process if needed and reports whether the job succeeded.
# Files and resources involved: depends on the job.
def run_in_worker_process(
    log_label, timeout_seconds, target_function, *positional_arguments
):  # returns (status, value)
    write_log_message(
        "DEBUG",
        f"[{log_label}] starting this job in a helper process; it is stopped if it takes longer than {timeout_seconds}s",
    )  # announce
    started_at = get_current_time()  # start time
    memory_amount = 0  # network jobs are never limited
    if target_function in (inspect_pdf_file, compress_pdf):
        memory_amount = get_memory_budget_megabytes()
        write_log_message(
            "DEBUG",
            f"[{log_label}] memory limit for this job: {f'{memory_amount} MB' if memory_amount else 'none'}",
        )
    process_context = multiprocessing.get_context(
        "spawn"
    )  # start a clean Python process
    receiving_pipe, sending_pipe = process_context.Pipe(duplex=False)  # one-way channel
    worker_process = process_context.Process(
        target=execute_in_worker,
        args=(
            sending_pipe,
            target_function,
            positional_arguments,
            script_settings.LOG_LEVEL_NUMBER,
            memory_amount,
        ),
        daemon=True,
    )  # define it
    if shutdown_requested.is_set():
        raise StopSignal()
    worker_process.start()  # run it
    sending_pipe.close()  # this side only receives
    write_log_message(
        "DEBUG",
        f"[{log_label}] helper process {worker_process.pid} is running; waiting for its answer",
    )
    try:  # always clean up the worker
        if not wait_for_answer(
            log_label, receiving_pipe, worker_process, timeout_seconds
        ):
            result_status, current_value = (
                "timeout",
                "time limit reached",
            )  # record the timeout
        else:  # an answer or a closed pipe
            try:  # reading may fail
                result_status, current_value = receiving_pipe.recv()  # read the answer
            except (EOFError, OSError):  # the pipe closed without one
                result_status, current_value = (
                    "killed",
                    "the worker process died",
                )  # record the crash
    finally:  # in every case
        worker_process.join(5)  # give it time to end
        if worker_process.is_alive():  # still running
            worker_process.kill()  # force it to stop
            worker_process.join()  # collect it
        receiving_pipe.close()  # close the pipe
    if (
        shutdown_requested.is_set()
    ):  # the job was ended by the shutdown: draw no conclusions
        raise StopSignal()
    if result_status == "killed" and target_function in (
        inspect_pdf_file,
        compress_pdf,
    ):
        if memory_amount or "out of memory" in str(
            current_value
        ):  # remember how much it had
            thread_local.memory_failed_mb = (
                memory_amount or get_available_memory_megabytes()
            )
    if result_status != "ok":  # something went wrong
        write_log_message(
            "WARN",
            f"[{log_label}] the job did NOT succeed ({result_status}): {current_value}",
        )  # report it
    write_log_message(
        "DEBUG",
        f"[{log_label}] job ended with result '{result_status}' after {get_current_time() - started_at}s",
    )  # duration
    return result_status, current_value  # result for the caller


# ---------------- Network retry ----------------


# Accepts either one key file or a folder. For a folder it returns the usual key names
# first, then any key with a matching .pub file.
# In more detail: Finds which SSH key files to offer to the server. The key contents
#   are never printed.
#
# IN DETAIL:
# Finds the private SSH key files to offer to the server.
# Files and resources involved: reads the SSH folder.
def find_private_keys(key_location):  # a key file, or the keys in a folder
    key_location = os.path.expanduser(key_location)  # expand ~
    if not os.path.isdir(key_location):  # a single key file
        return [key_location]  # use it
    usual_keys = [
        os.path.join(key_location, item_name)
        for item_name in ("id_ed25519", "id_ecdsa", "id_rsa")
    ]  # tried first
    other_keys = sorted(
        file_path[:-4]
        for file_path in glob.glob(os.path.join(glob.escape(key_location), "*.pub"))
    )  # any key that has a .pub file
    return [
        file_path
        for file_path in dict.fromkeys(usual_keys + other_keys)
        if os.path.isfile(file_path)
    ]  # existing files, no duplicates


# Collects the SSH settings into a plain dictionary that can be handed to a helper
# process.
# In more detail: Plain data is collected because helper processes cannot share
#   objects with the main script.
#
# IN DETAIL:
# Gathers the SSH settings to hand to a helper process.
# Files and resources involved: none.
def get_ssh_settings():  # options handed to network workers
    return {  # plain data can be sent to a process
        "private_keys": (
            find_private_keys(script_settings.SSH_KEY_PATH or "~/.ssh")
        ),  # keys to try
        "username": script_settings.SSH_USERNAME,  # fallback user
        "use_agent": script_settings.SSH_USE_AGENT,  # agent switch
    }  # end of the settings


# Returns the first waiting time between retries, never longer than the configured
# maximum.
# In more detail: The pause after the first failure, kept within the configured
#   maximum.
#
# IN DETAIL:
# Chooses the first pause before a retry.
# Files and resources involved: none.
def get_first_retry_delay():  # first pause
    return min(
        script_settings.NETWORK_RETRY_DELAY_SECONDS,
        script_settings.NETWORK_RETRY_MAX_DELAY_SECONDS,
    )  # capped


# Doubles the waiting time, up to the configured maximum.
# In more detail: Each further failure doubles the pause, so an unreachable server
#   is not contacted constantly.
#
# IN DETAIL:
# Doubles the pause after every failure, up to a maximum.
# Files and resources involved: none.
def get_next_retry_delay(retry_delay):  # following pause
    return min(
        retry_delay * 2, script_settings.NETWORK_RETRY_MAX_DELAY_SECONDS
    )  # double, capped


# Logs the wait and sleeps for that long.
# What it does and why: Pauses after a failure, so a temporary problem has time to
#   clear.
# Files used or changed: none.
#
# IN DETAIL:
# Pauses before trying again. Ctrl+C still works during the pause, and nothing is lost
# by waiting.
# Files and resources involved: none.
def wait_before_retry(retry_delay):
    write_log_message(
        "INFO",
        f"That did not work, so I will wait {format_duration(retry_delay)} and then try again. "
        "Nothing is lost while I wait.",
    )
    if shutdown_requested.wait(retry_delay):
        raise StopSignal()


# ---------------- Extra logs ----------------


# Runs in a background thread and copies new lines from another program's log into this
# output. It reopens the file when it is replaced or truncated.
# What it does and why: Copies new lines of another program's log into this output.
# Files used or changed: reads the files named in EXTRA_LOG_FILES.
#
# IN DETAIL:
# Copies new lines from another program's log file into this log.
# Files and resources involved: reads that log.
def follow_log_file(file_path):  # print lines added to another log
    log_label = os.path.basename(file_path)  # short name
    log_file, pending_text, first_opening = None, "", True  # reader state
    while True:  # runs until the script ends
        try:  # the file may vanish
            if log_file is None:  # not open
                log_file = open(file_path, errors="backslashreplace")  # open it
                if first_opening:  # at startup
                    log_file.seek(0, os.SEEK_END)  # skip old lines
            text_content = log_file.readline()  # read new text
            if text_content:  # something arrived
                pending_text += text_content  # collect it
                if pending_text.endswith("\n"):  # the line is complete
                    write_log_message(
                        "INFO", f"[line from {log_label}] {pending_text[:-1]}"
                    )  # print it
                    pending_text = ""  # start the next line
                continue  # read more
            result_status = os.stat(file_path)  # check the file on disk
            was_replaced = (
                result_status.st_ino != os.fstat(log_file.fileno()).st_ino
            )  # a new file took its name
            if (
                was_replaced or result_status.st_size < log_file.tell()
            ):  # replaced or truncated
                log_file.close()  # close the old one
                log_file = None  # reopen next time
        except OSError:  # cannot read it now
            if log_file:  # it was open
                log_file.close()  # close it
            log_file = None  # reopen next time
        first_opening = False  # later openings start at the top
        time.sleep(1)  # wait for more text


# Starts one follow_log_file thread for every file named in EXTRA_LOG_FILES, expanding
# wildcards.
# What it does and why: Starts a reader for each extra log file you listed.
# Files used or changed: reads the files named in EXTRA_LOG_FILES.
#
# IN DETAIL:
# Starts one background reader for each extra log file you asked for.
# Files and resources involved: reads those logs.
def start_following_extra_logs():  # start one reader per file
    for (
        file_pattern
    ) in script_settings.EXTRA_LOG_FILES.split():  # space-separated names
        for file_path in sorted(glob.glob(file_pattern)) or [
            file_pattern
        ]:  # expand wildcards
            write_log_message(
                "INFO",
                f"Copying new lines of another program's log into this output: {file_path}",
            )  # announce
            threading.Thread(
                target=follow_log_file, args=(file_path,), daemon=True
            ).start()  # background reader


# ---------------- Statistics ----------------


# Logs the totals since start: PDFs made smaller, kept, too large and deleted, bytes
# saved, and what was pushed.
# What it does and why: Totals what has been compressed, kept, deleted and uploaded
#   since the script started.
# Files used or changed: none.
#
# IN DETAIL:
# Prints totals since the script started: PDFs made smaller, space saved and files
# uploaded.
# Files and resources involved: none.
def log_statistics():  # totals so far
    saved_bytes = runtime_state.bytes_before - runtime_state.bytes_after  # bytes saved
    saved_percent = (
        saved_bytes * 100 // runtime_state.bytes_before
        if runtime_state.bytes_before > 0
        else 0
    )  # share saved
    running_seconds = (
        get_current_time() - runtime_state.started if runtime_state.started else 0
    )  # running time
    write_log_message(
        "INFO",
        f"STATS (totals since start): running for {format_duration(running_seconds)}, {runtime_state.cycle} check cycle(s)",
    )  # time
    write_log_message(
        "INFO",
        f"STATS: {runtime_state.compressed} PDF(s) made smaller, {runtime_state.kept} left at their original size",
    )  # PDFs
    write_log_message(
        "INFO",
        f"STATS: {runtime_state.oversized} PDF(s) too large for GitHub (not uploaded), {runtime_state.deleted} damaged PDF(s) deleted",
    )  # problems
    write_log_message(
        "INFO",
        f"STATS: PDFs took {format_bytes(runtime_state.bytes_before)} before and {format_bytes(runtime_state.bytes_after)} after compression; saved {format_bytes(saved_bytes)} ({saved_percent}%)",
    )  # sizes
    write_log_message(
        "INFO",
        f"STATS: {runtime_state.pushes} push(es) done, {runtime_state.files_pushed} file(s) and {format_bytes(runtime_state.bytes_pushed)} uploaded",
    )  # uploads


# Every HEARTBEAT_SECONDS, logs how full the next batch is, how long since the last
# push, free disk space and the totals. The check happens once per cycle, so long jobs
# delay it.
# What it does and why: A regular sign that the script is alive, with batch size and
#   free disk space.
# Files used or changed: reads disk usage only.
#
# IN DETAIL:
# Regularly confirms that the script is alive and shows how full the next batch is.
# Files and resources involved: reads disk usage.
def log_heartbeat_if_due(files_involved, size_in_bytes, age_seconds):
    current_time_seconds = get_current_time()
    if (
        current_time_seconds - runtime_state.last_heartbeat
        < script_settings.HEARTBEAT_SECONDS
    ):
        return
    runtime_state.last_heartbeat = current_time_seconds
    write_log_message(
        "INFO",
        f"I am still running. The next batch has {files_involved} of "
        f"{script_settings.MAX_BATCH_SIZE} files ({format_bytes(size_in_bytes)} of "
        f"{format_bytes(script_settings.MAX_BATCH_BYTES)}). The last batch was committed "
        f"{format_duration(age_seconds)} ago, and a new one is committed after at most "
        f"{format_duration(script_settings.MAX_SECONDS_BETWEEN_PUSHES)}. Free disk space "
        f"here is {get_available_megabytes('.')} MB.",
    )
    log_statistics()


# ---------------- Startup checks ----------------


# Walks up from a folder until it finds one that contains .git. Returns "" if there is
# none.
# In more detail: Lets the script be started from any folder inside the repository.
#
# IN DETAIL:
# Walks upward from a folder until it finds the folder that contains .git.
# Files and resources involved: reads folder names.
def find_repository_root(start_directory):  # folder holding .git, or "" if none
    start_directory = os.path.realpath(start_directory)
    while not os.path.exists(os.path.join(start_directory, ".git")):
        if start_directory == os.path.dirname(start_directory):
            return ""
        start_directory = os.path.dirname(start_directory)
    return start_directory


# Prevents two copies of the script from working on the same repository, using a Linux
# abstract socket named after the repository path. No lock file is created and the
# kernel releases it when the process ends.
# What it does and why: Stops a second copy of the script from working on the same
#   repository at the same time.
# Files used or changed: creates no file (on macOS it locks the repository folder).
#
# IN DETAIL:
# Makes sure only one copy of this script works on the repository, because two copies
# could interfere with each other.
# Files and resources involved: no lock file is created.
def acquire_single_instance_lock():  # one process per repository, no lock file
    matching_items = find_repository_root(script_settings.REPOSITORY_DIRECTORY)
    target_path = (
        matching_items or script_settings.REPOSITORY_DIRECTORY
    )  # .git folder if present
    checksum_value = calculate_checksum(
        os.fsencode(os.path.normcase(os.path.realpath(target_path)))
    )
    item_name = f"\0auto-sync-{checksum_value}"  # leading NUL: Linux abstract socket, not a file
    write_log_message(
        "DEBUG",
        "Making sure no other copy of this script is already running on this repository",
    )
    if sys.platform == "win32":  # a named mutex, freed automatically when we exit
        runtime_state.lock_socket = kernel32.CreateMutexW(
            None, False, f"auto-sync-{checksum_value}"
        )
        if not runtime_state.lock_socket or ctypes.get_last_error() == 183:
            raise FatalError("Cannot lock; another instance is probably running.")
        return
    if not IS_LINUX:  # macOS: lock the folder itself, no file is created
        runtime_state.lock_socket = os.open(target_path, os.O_RDONLY)
        try:
            fcntl.flock(runtime_state.lock_socket, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as caught_error:
            raise FatalError(
                f"Cannot lock; another instance is probably running: {caught_error}"
            )
        return
    runtime_state.lock_socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:  # the kernel lets only one process bind a name
        runtime_state.lock_socket.bind(item_name)  # freed automatically when we exit
    except OSError as caught_error:
        raise FatalError(
            f"Cannot lock; another instance is probably running: {caught_error}"
        )


# Opens the repository, makes its top folder the working folder and refuses to continue
# if there are unresolved conflicts, an unfinished rebase or Git LFS.
# What it does and why: Finds the repository and refuses to start if it is in an
#   unsafe state, such as an unresolved conflict.
# Files used or changed: reads .git and .gitattributes.
#
# IN DETAIL:
# Opens the repository and refuses to continue if there is an unresolved conflict, an
# unfinished rebase or Git LFS.
# Files and resources involved: reads .git and .gitattributes.
def enter_repository_root():  # open the repository
    repository_root = find_repository_root(script_settings.REPOSITORY_DIRECTORY)
    if not repository_root:
        raise FatalError(
            f"'{script_settings.REPOSITORY_DIRECTORY}' is not inside a Git repository."
        )
    os.chdir(repository_root)  # paths are relative to it
    git_repository = Repo(repository_root)
    runtime_state.repository = git_repository
    write_log_message(
        "INFO",
        f"Watching this repository for new, changed and deleted files: {repository_root}",
    )
    write_log_message(
        "DEBUG", "Checking for unresolved conflicts, an unfinished rebase and Git LFS"
    )
    if git_repository.open_index().has_conflicts():
        raise FatalError("The repository has unresolved conflicts.")
    if any(
        os.path.isdir(os.path.join(git_repository.controldir(), item_name))
        for item_name in ("rebase-merge", "rebase-apply")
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


# Creates .git/auto-sync-tmp, the only place for temporary files: working copies,
# compressed copies and files waiting to replace originals. Whatever an earlier run left
# there (crash, power cut, kill) is deleted first. This is safe because only one copy of
# the script runs per repository. It is on disk, not in a RAM-backed /tmp.
# What it does and why: Creates a clean scratch folder and removes leftovers from an
#   earlier run.
# Files used or changed: deletes and recreates .git/auto-sync-tmp.
#
# IN DETAIL:
# Creates an empty folder for scratch copies and removes leftovers of an earlier run.
# Files and resources involved: deletes and creates .git/auto-sync-tmp.
def prepare_temporary_directory():
    folder_path = os.path.join(runtime_state.repository.controldir(), "auto-sync-tmp")
    if os.path.lexists(folder_path):
        write_log_message(
            "INFO", f"Removing temporary files of an earlier run: {folder_path}"
        )
        shutil.rmtree(folder_path)
    os.makedirs(folder_path)
    remove_file(get_memory_list_path() + ".new")  # half-written list, if any
    runtime_state.work_directory = runtime_state.staging_directory = folder_path
    write_log_message("INFO", f"Temporary files are kept in {folder_path}")


# Reads one value from the Git configuration and returns "" when it is not set.
# In more detail: Reads settings from the Git configuration without changing them.
#
# IN DETAIL:
# Reads one value from the Git configuration.
# Files and resources involved: reads Git configuration.
@with_git_lock
def get_config_value(
    config_section, item_name
):  # text from the Git configuration, or ""
    try:
        return (
            runtime_state.repository.get_config_stack()
            .get(config_section, item_name)
            .decode()
        )
    except KeyError:
        return ""


# Works out the checked-out branch, its remote, the remote branch it follows and the
# URLs. Stops with an explanation if the branch has no upstream.
# In more detail: Every upload needs to know which branch is checked out and where
#   it is sent.
#
# IN DETAIL:
# Finds the current branch and the remote branch it is pushed to.
# Files and resources involved: reads .git.
@with_git_lock
def get_upstream_branch():  # current branch and where it is pushed
    remote_references = runtime_state.repository.refs
    head_reference = remote_references.get_symrefs().get(b"HEAD", b"")
    if (
        not head_reference.startswith(b"refs/heads/")
        or head_reference not in remote_references
    ):
        raise FatalError("Check out a branch that has at least one commit.")
    branch_name = head_reference[len(b"refs/heads/") :].decode()
    remote_name = get_config_value((b"branch", branch_name.encode()), b"remote")
    merge_reference = get_config_value(
        (b"branch", branch_name.encode()), b"merge"
    ).encode()
    short_name = merge_reference.removeprefix(b"refs/heads/").decode()
    tracking_reference = f"refs/remotes/{remote_name}/{short_name}".encode()
    if (
        not remote_name
        or not merge_reference
        or tracking_reference not in remote_references
    ):
        raise FatalError(
            "The current branch has no upstream. Run: git push -u origin <branch>"
        )
    return SimpleNamespace(
        branch=branch_name,
        remote=remote_name,
        merge=merge_reference,
        tracking=tracking_reference,
        name=f"{remote_name}/{short_name}",
        url=get_config_value((b"remote", remote_name.encode()), b"url"),
        push_url=get_config_value((b"remote", remote_name.encode()), b"pushurl"),
    )


# Counts the commits that can be reached from include but not from exclude, like git
# rev-list --count exclude..include.
# In more detail: Used to tell whether there are commits still to upload or to
#   download.
#
# IN DETAIL:
# Counts commits that one version has and another does not.
# Files and resources involved: reads .git.
@with_git_lock
def count_commits(
    included_commit, excluded_items
):  # commits reachable from one but not the other
    commit_walker = runtime_state.repository.get_walker(
        include=[included_commit], exclude=[excluded_items]
    )
    return sum(1 for _ in commit_walker)


# Rewrites an http or https remote URL into the SSH form and leaves other URLs as they
# are. Any user name, password and port in the web URL are dropped.
# In more detail: Converts a web address into SSH form and drops any password that
#   was stored in it.
#
# IN DETAIL:
# Rewrites a web address of a repository into the SSH form.
# Files and resources involved: none.
def to_ssh_url(remote_url, user_name):  # http(s) URL -> SSH form; others unchanged
    address_parts = urllib.parse.urlsplit(remote_url)
    if address_parts.scheme not in ("http", "https"):
        return remote_url
    # any HTTPS user name, password and port are dropped
    return f"{user_name}@{address_parts.netloc.rsplit('@', 1)[-1].split(':')[0]}:{address_parts.path.strip('/')}"


# Applies to_ssh_url to the remote's url and pushurl and saves any change in the
# repository's Git configuration.
# What it does and why: Rewrites a web address for the remote into SSH form, because
#   only SSH is supported.
# Files used or changed: may change .git/config.
#
# IN DETAIL:
# Saves the SSH form of the remote address, because only SSH is supported.
# Files and resources involved: writes .git/config.
def convert_remote_to_ssh(remote_name):  # saved in the repository's Git config
    git_config = runtime_state.repository.get_config()
    config_section = (b"remote", remote_name.encode())
    for entry_key in (b"url", b"pushurl"):
        try:
            remote_url = git_config.get(config_section, entry_key).decode()
        except KeyError:
            continue
        new_url = to_ssh_url(remote_url, script_settings.SSH_USERNAME)
        if new_url != remote_url:
            git_config.set(config_section, entry_key, new_url.encode())
            git_config.write_to_path()
            write_log_message(
                "INFO",
                f"Changed the {entry_key.decode()} of remote '{remote_name}' from HTTPS to SSH (only SSH is supported): {new_url}",
            )


# At startup, converts the remote to SSH if needed and checks the URL and key path. It
# does not use the network; the connection is tested before the first push.
# What it does and why: Checks the remote address and SSH key path before real work
#   starts.
# Files used or changed: reads .git/config; may change it.
#
# IN DETAIL:
# Checks the remote settings at startup, so that problems appear immediately.
# Files and resources involved: reads and may write .git/config.
def verify_remote_access():  # test the login early
    write_log_message("DEBUG", "Checking the remote settings")
    remote_name = get_upstream_branch().remote
    convert_remote_to_ssh(remote_name)  # HTTPS becomes SSH
    upstream_branch = get_upstream_branch()
    for remote_url in filter(None, (upstream_branch.url, upstream_branch.push_url)):
        if not parse_ssh_url(remote_url):
            raise FatalError(
                f"Remote '{remote_name}' is not SSH. "
                f"Run: git remote set-url {remote_name} git@HOST:USER/REPO.git"
            )  # stop without printing the URL, which may hold a password
    write_log_message(
        "INFO", f"Pushing to branch '{upstream_branch.name}' at {upstream_branch.url}"
    )
    if script_settings.SSH_KEY_PATH and not os.path.exists(
        os.path.expanduser(script_settings.SSH_KEY_PATH)
    ):
        raise FatalError(
            f"SSH_KEY_PATH '{script_settings.SSH_KEY_PATH}' does not exist."
        )


# Stops the script when the disk of the repository or of the temporary folder has less
# than MIN_FREE_DISK_MB free.
# What it does and why: Stops the script before a full disk can damage files.
# Files used or changed: reads disk usage only.
#
# IN DETAIL:
# Stops the script if the disk is nearly full, because a full disk could damage files.
# Files and resources involved: reads disk usage.
def verify_free_disk_space():  # a full disk could damage files
    repository_free = get_available_megabytes(".")  # repository disk
    work_free = get_available_megabytes(runtime_state.work_directory)  # temporary disk
    if repository_free < script_settings.MIN_FREE_DISK_MB:  # too little
        raise FatalError(
            f"Only {repository_free} MB free where the repository lives."
        )  # stop
    if work_free < script_settings.MIN_FREE_DISK_MB:  # too little
        raise FatalError(
            f"Only {work_free} MB free in the temporary directory."
        )  # stop
    write_log_message(
        "DEBUG",
        f"Enough free disk space: repository {repository_free} MB, temporary folder {work_free} MB (at least {script_settings.MIN_FREE_DISK_MB} MB needed)",
    )  # report


# Logs the details useful for troubleshooting: versions, user, processor cores, memory,
# branch, commit, object format and the number of pending files.
# What it does and why: Records versions, hardware and repository state for
#   troubleshooting.
# Files used or changed: reads the repository; changes nothing.
#
# IN DETAIL:
# Prints details about the computer, program versions and repository, useful when
# something goes wrong.
# Files and resources involved: reads .git.
def log_environment_report():  # details for troubleshooting
    if importlib.metadata.version("dulwich") != TESTED_DULWICH_VERSION:
        write_log_message(
            "WARN",
            f"dulwich {importlib.metadata.version('dulwich')} is installed, but this script was tested with {TESTED_DULWICH_VERSION}. "
            f"If SHA-256 push or fetch fails, run: pip install dulwich=={TESTED_DULWICH_VERSION}",
        )
    try:  # the user may have no name
        user_name = getpass.getuser()
    except (KeyError, OSError):
        user_name = "unknown"
    write_log_message(
        "INFO",
        f"This script is process {os.getpid()}, run by user {user_name} on host {platform.node() or 'unknown'}",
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
        f"Computer: {get_cpu_count()} CPU core(s) usable, {get_available_memory_megabytes()} MB memory available",
    )  # hardware
    write_log_message(
        "INFO",
        f"Git: on branch {get_upstream_branch().branch}, latest commit {runtime_state.repository.head().decode()[:7]}, object format {runtime_state.repository.object_format.name} (detected automatically)",
    )
    pending_items = get_paths_with_status(
        WORKTREE_CHANGED | WORKTREE_DELETED | STAGED_ANY
    )
    write_log_message(
        "INFO", f"{len(pending_items)} file(s) are already waiting to be processed"
    )


# ---------------- Git helpers ----------------

WORKTREE_CHANGED, WORKTREE_DELETED, STAGED_PRESENT, STAGED_DELETED = 1, 2, 4, 8
STAGED_ANY = STAGED_PRESENT | STAGED_DELETED


# Asks Dulwich for the repository status and returns the paths whose state matches the
# flags (changed, deleted or staged). Folders are left out.
# What it does and why: Asks Git which files are new, changed, deleted or staged.
# Files used or changed: reads the repository.
status_cache = None  # path -> status bits; None = scan again


# Call after anything that changes the index, HEAD, ignore rules or your files.
#
# IN DETAIL:
# Throws away the remembered list of changed files after something changed, so that the
# next question scans again.
# Files and resources involved: none.
@with_git_lock
def forget_status():
    global status_cache
    status_cache = None


#
# IN DETAIL:
# Scans the repository for new, changed, deleted and staged files, and remembers the
# answer because scanning is slow.
# Files and resources involved: reads the repository.
@with_git_lock
def read_status():  # scanning is slow, so the result is reused
    global status_cache
    if status_cache is not None:
        return status_cache
    job_result = porcelain.status(runtime_state.repository.path, untracked_files="all")
    matching_items = {}
    # untracked paths come with "\\" on Windows; Git itself always uses "/"
    untracked_file_paths = [
        os.fsdecode(untracked_path).replace(os.sep, "/")
        for untracked_path in job_result.untracked
    ]
    for item_name in [os.fsdecode(file_path) for file_path in job_result.unstaged]:
        matching_items[item_name] = (
            WORKTREE_CHANGED if os.path.lexists(item_name) else WORKTREE_DELETED
        )
    for item_name in untracked_file_paths:
        matching_items[item_name] = matching_items.get(item_name, 0) | WORKTREE_CHANGED
    for value_kind, file_paths in job_result.staged.items():
        status_bit = STAGED_DELETED if value_kind == "delete" else STAGED_PRESENT
        for item_name in map(os.fsdecode, file_paths):
            matching_items[item_name] = matching_items.get(item_name, 0) | status_bit
    status_cache = matching_items
    return matching_items


#
# IN DETAIL:
# Picks from the scan the files that are in the requested state.
# Files and resources involved: reads the repository.
@with_git_lock
def get_paths_with_status(status_flags):  # paths matching the flags
    matching_items = read_status()
    return [
        file_path
        for file_path, result_status in matching_items.items()
        if result_status & status_flags
        and (os.path.islink(file_path) or not os.path.isdir(file_path))
    ]


# PDFs that are new, or whose content differs from what Git has. Unchanged ones are
# ignored.
# What it does and why: Lists PDFs that are new or differ from what Git has;
#   unchanged ones are ignored.
# Files used or changed: reads the repository.
#
# IN DETAIL:
# Lists the PDFs that are new or changed.
# Files and resources involved: reads the repository.
@with_git_lock
def get_changed_pdfs():
    return [
        file_path
        for file_path in get_paths_with_status(WORKTREE_CHANGED)
        if is_pdf(file_path)
    ]


# True when the path is in the Git index.
# In more detail: A tracked file is one Git already knows about, which matters for
#   deletions and ignore rules.
#
# IN DETAIL:
# Checks whether Git already knows a file.
# Files and resources involved: reads .git/index.
@with_git_lock
def is_tracked(file_path):  # does Git know the file?
    return os.fsencode(file_path) in runtime_state.repository.open_index()


# Number of files, including deletions, waiting for the next commit.
# In more detail: Used to respect the limit on how many files one commit may hold.
#
# IN DETAIL:
# Counts the files waiting for the next commit.
# Files and resources involved: reads .git.
@with_git_lock
def count_staged_files():  # files waiting for a commit
    return len(get_paths_with_status(STAGED_ANY))  # count them


# Total size on disk of the staged files. Deleted files add nothing.
# In more detail: Used to respect the size limit of one upload.
#
# IN DETAIL:
# Adds up the size of the files waiting for the next commit.
# Files and resources involved: reads file details.
@with_git_lock
def count_staged_bytes():  # size of staged files
    file_signatures = map(
        get_file_signature, get_paths_with_status(STAGED_PRESENT)
    )  # sizes from disk
    return sum(
        file_signature[1] for file_signature in file_signatures if file_signature
    )  # total


# Stages the given paths, like git add, including deletions. A failure stops the script.
# What it does and why: Marks files to go into the next commit, like git add.
# Files used or changed: changes .git/index and adds Git objects.
#
# IN DETAIL:
# Records the current state of files, including deletions, for the next commit, the same
# as git add.
# Files and resources involved: writes .git.
@with_git_lock
def stage_paths(file_paths, failure_message):  # like "git add", including deletions
    try:
        forget_status()
        runtime_state.repository.get_worktree().stage(file_paths)
    except Exception as caught_error:
        raise FatalError(f"{failure_message} ({caught_error})")
    for file_path in file_paths:
        write_log_message(
            "DEBUG",
            f"Staged '{file_path}' (its current state goes into the next commit)",
        )


# Adds a rule to .git/info/exclude, which ignores files on this computer only and leaves
# .gitignore alone.
# What it does and why: Makes Git ignore a path on this computer only.
# Files used or changed: changes .git/info/exclude; your .gitignore is untouched.
#
# IN DETAIL:
# Tells Git on this computer only to ignore something, without editing your .gitignore.
# Files and resources involved: writes .git/info/exclude.
@with_git_lock
def add_local_ignore_rule(ignore_rule):  # ignore without editing .gitignore
    exclude_path = os.path.join(runtime_state.repository.commondir(), "info", "exclude")
    os.makedirs(os.path.dirname(exclude_path), exist_ok=True)  # make its folder
    try:  # it may not exist yet
        with open(exclude_path, "rb") as exclude_file:  # open for reading
            file_content = exclude_file.read()  # current rules
    except FileNotFoundError:  # no file
        file_content = b""  # no rules
    encoded_rule = os.fsencode(ignore_rule)  # as bytes
    if encoded_rule in file_content.split(b"\n"):  # already listed
        return  # no duplicate
    with open(exclude_path, "ab") as exclude_file:  # open for appending
        if file_content and not file_content.endswith(b"\n"):  # unfinished last line
            exclude_file.write(b"\n")  # end it
        exclude_file.write(encoded_rule + b"\n")  # add the rule
    forget_status()
    write_log_message(
        "INFO",
        f"Told Git to ignore '{ignore_rule}' on this computer only (written to .git/info/exclude)",
    )  # report


# Ignores a file that is over the size limit, escaping characters that would otherwise
# act as wildcards. The rule does not affect a file Git already tracks.
# What it does and why: Keeps a file that is too large for GitHub out of the upload.
# Files used or changed: the file stays on disk; .git/info/exclude gets a rule.
#
# IN DETAIL:
# Marks a file that is too large for GitHub to be ignored, so that it does not block the
# upload.
# Files and resources involved: writes .git/info/exclude.
def exclude_oversized_file(file_path):  # GitHub would refuse it
    escaped_path = re.sub(
        r"([\]\[\\*?])", r"\\\1", file_path
    )  # escape wildcard characters
    escaped_path = re.sub(r" \Z", r"\\ ", escaped_path)  # escape a trailing space
    add_local_ignore_rule(f"/{escaped_path}")  # anchor at the top folder
    write_log_message(
        "WARN",
        f"'{file_path}' is larger than {format_bytes(script_settings.GITHUB_MAX_FILE_BYTES)}, the file size limit, so it will NOT be uploaded",
    )  # report


# ---------------- Choosing files ----------------


# Looks through the running processes for one that has this file open. Processes this
# user may not inspect are skipped, so it cannot see everything.
# What it does and why: Checks whether another program is using a file.
# Files used or changed: does not read its content.
#
# IN DETAIL:
# Makes one list of every file that any program currently has open.
# Files and resources involved: reads system figures.
def list_open_files():  # every file any process has open
    matching_items = set()
    for running_process in psutil.process_iter():
        try:  # some cannot be inspected
            matching_items.update(
                open_file.path for open_file in running_process.open_files()
            )
        except (psutil.Error, OSError):
            continue
    return matching_items


#
# IN DETAIL:
# Checks whether another program is still using a file.
# Files and resources involved: reads system figures.
def is_open_elsewhere(file_path, open_files=None):  # is another process using the file?
    if sys.platform == "win32":  # ask to open it without sharing it with anyone
        file_handle = kernel32.CreateFileW(
            os.path.abspath(file_path), 0x80000000, 0, None, 3, 0x80, None
        )
        if file_handle == wintypes.HANDLE(-1).value:
            return ctypes.get_last_error() == 32  # sharing violation
        kernel32.CloseHandle(file_handle)
        return False
    if open_files is None:
        open_files = list_open_files()
    return os.path.realpath(file_path) in open_files


# A PDF is ready when it exists, has no matching .part file, has been unchanged for
# PDF_SETTLE_SECONDS and no visible process has it open.
# What it does and why: Makes sure a PDF is complete and not in use before it is
#   handled.
# Files used or changed: looks at the PDF and any matching .part file.
#
# IN DETAIL:
# Decides whether a PDF is safe to work on: it exists, has no .part file, has not
# changed recently and no program has it open.
# Files and resources involved: reads file details.
def is_pdf_finished_downloading(file_path, open_files=None):  # complete and unused?
    file_signature = get_file_signature(file_path)  # time and size
    if file_signature is None:  # gone
        write_decision_message(
            f"NOT READY '{file_path}': the file no longer exists"
        )  # report
        return False  # not ready
    age_seconds = get_current_time() - file_signature[0]  # seconds since modified
    if os.path.exists(f"{file_path}.part"):  # download in progress
        write_decision_message(
            f"NOT READY '{file_path}' (modified {age_seconds}s ago): a .part file exists, so it is still downloading"
        )  # report
        return False  # not ready
    if age_seconds < script_settings.PDF_SETTLE_SECONDS:  # changed recently
        write_decision_message(
            f"NOT READY '{file_path}' (modified {age_seconds}s ago): it must stay unchanged for {script_settings.PDF_SETTLE_SECONDS}s first"
        )  # report
        return False  # not ready
    write_log_message(
        "DEBUG",
        f"Checking that no other program still has '{file_path}' open (it could still be writing)",
    )
    if is_open_elsewhere(file_path, open_files):  # still open
        write_decision_message(
            f"NOT READY '{file_path}' (modified {age_seconds}s ago): another program has it open"
        )  # report
        return False  # not ready
    return True  # ready


# Returns up to limit new or changed PDFs that are ready, smallest first. Files skipped
# earlier stay skipped until they change.
# What it does and why: Picks new or changed PDFs that are ready, smallest first.
# Files used or changed: reads file sizes and times.
#
# IN DETAIL:
# Chooses the PDFs that are ready now, smallest first, as many as fit in the batch.
# Files and resources involved: reads the repository.
def list_pdfs_to_compress(
    maximum_allowed, excluded_items=()
):  # ready PDFs, smallest first
    candidate_files = []  # possible files
    current_time = get_current_time()  # now
    for file_path in get_changed_pdfs():  # unchanged PDFs are ignored
        if file_path in excluded_items:  # a worker has it
            continue
        file_signature = get_file_signature(file_path)  # time and size
        if file_signature is None:  # gone
            continue  # skip
        modified_time, size_in_bytes = file_signature  # split the pair
        if current_time - modified_time < script_settings.PDF_SETTLE_SECONDS:  # too new
            write_decision_message(
                f"NOT READY '{file_path}': changed too recently, will look again later"
            )  # report
            continue  # skip
        if (
            runtime_state.skipped_pdfs.get(file_path) == file_signature
        ):  # unchanged since skipped
            continue
        write_log_message(
            "DEBUG",
            f"Found new or changed PDF '{file_path}': {format_bytes(size_in_bytes)}, last changed {current_time - modified_time}s ago",
        )
        candidate_files.append(
            (size_in_bytes, os.fsencode(file_path), file_path)
        )  # sort key and path
    approved_paths = []  # accepted files
    write_log_message(
        "DEBUG",
        f"{len(candidate_files)} PDF(s) could be processed; the batch has room for {maximum_allowed}. Smallest go first",
    )
    open_files = None
    if candidate_files and sys.platform != "win32":
        open_files = list_open_files()  # shared by all candidates
    for _, _, file_path in sorted(candidate_files):  # smallest first
        if len(approved_paths) >= maximum_allowed:  # batch full
            break  # stop
        if is_pdf_finished_downloading(file_path, open_files):  # passes the checks
            write_decision_message(
                f"READY '{file_path}': fully downloaded and not in use"
            )  # report
            approved_paths.append(file_path)  # accept
    return approved_paths  # result


# Chooses the other changes to stage: non-PDF files that are new or modified, and
# deletions of any type, within the room left in the batch.
# What it does and why: Picks non-PDF changes and deletions that fit in this batch.
# Files used or changed: reads file sizes and times.
PARTIAL_SUFFIXES = (".part", ".crdownload")  # unfinished downloads


#
# IN DETAIL:
# Chooses the other changed and deleted files that go into the next commit, respecting
# the file count and size limits.
# Files and resources involved: reads the repository.
def list_other_changed_files(room_files, room_bytes):  # non-PDF changes and deletions
    file_paths = [
        file_path
        for file_path in get_paths_with_status(WORKTREE_CHANGED)
        if not is_pdf(file_path)
    ]  # changes
    file_paths += get_paths_with_status(WORKTREE_DELETED)  # deletions of any type
    write_log_message(
        "DEBUG",
        f"{len(file_paths)} other change(s) or deletion(s) found; room for {room_files} file(s) and {format_bytes(max(room_bytes, 0))}",
    )
    approved_paths = []  # accepted files
    for file_path in sorted(set(file_paths), key=os.fsencode):  # stable order
        if file_path.lower().endswith(PARTIAL_SUFFIXES) and not is_tracked(file_path):
            write_decision_message(f"SKIPPED '{file_path}': unfinished download")
            continue
        if not os.path.lexists(file_path):  # missing from disk
            if not is_tracked(file_path):  # never known to Git
                write_decision_message(
                    f"SKIPPED '{file_path}': it disappeared before it could be staged"
                )  # report
            elif room_files > 0:  # deletion fits
                write_decision_message(
                    f"ACCEPTED '{file_path}': it was deleted, so the deletion will be committed"
                )  # report
                room_files -= 1  # use one place
                approved_paths.append(file_path)  # accept
            else:  # no room
                write_decision_message(
                    f"WAITING '{file_path}': the batch is full, so it goes in the next one"
                )  # report
            continue  # next path
        file_signature = get_file_signature(file_path)  # time and size
        if file_signature is None:  # gone
            continue  # skip
        modified_time, size_in_bytes = file_signature  # split the pair
        if (
            get_current_time() - modified_time < script_settings.PDF_SETTLE_SECONDS
        ):  # too new
            write_decision_message(
                f"NOT READY '{file_path}': changed too recently, will look again later"
            )  # report
        elif size_in_bytes > script_settings.GITHUB_MAX_FILE_BYTES:  # too large
            if not is_tracked(file_path):  # untracked files can be ignored
                exclude_oversized_file(file_path)  # ignore it
            write_decision_message(
                f"SKIPPED '{file_path}': larger than the file size limit"
            )  # report
        elif room_files <= 0 or room_bytes <= 0:  # batch full
            write_decision_message(
                f"WAITING '{file_path}': the batch is full, so it goes in the next one"
            )  # report
        else:  # all checks passed
            write_decision_message(
                f"ACCEPTED '{file_path}': it will be staged unchanged"
            )  # report
            room_files -= 1  # use one place
            room_bytes -= size_in_bytes  # use the space
            approved_paths.append(file_path)  # accept
    return approved_paths  # result


# ---------------- PDF validation and compression ----------------


# Summarises page dimensions, for example "595x842 pt x 60".
# In more detail: Makes page dimensions short enough to read in one line.
#
# IN DETAIL:
# Summarises the page dimensions of a PDF.
# Files and resources involved: none.
def describe_page_sizes(page_dimensions):  # text such as "595x842 pt x 60"
    return ", ".join(
        f"{image_width}x{image_height} pt x {item_count}"
        for (image_width, image_height), item_count in collections.Counter(
            page_dimensions
        ).items()
    )  # one entry per page size


# Cheap check before the PDF library is used: the file must not be empty and must have a
# %PDF- header near the start. Returns (verdict, reason).
# What it does and why: A quick check for an empty file or a missing PDF header.
# Files used or changed: reads the first 1024 bytes.
#
# IN DETAIL:
# A quick first test: the file must not be empty and must contain a PDF header.
# Files and resources involved: reads the start of the PDF.
def validate_pdf_before_opening(
    file_path,
):  # quick checks on the raw bytes: (verdict, reason)
    try:  # reading may fail
        if os.path.getsize(file_path) == 0:  # a zero-byte file is never valid
            return 1, "file is empty (0 bytes)"  # damaged
        with open(file_path, "rb") as pdf_file:  # read without parsing the PDF
            file_beginning = pdf_file.read(1024)  # the header must be near the start
    except OSError as caught_error:  # permission or disk problem
        return 2, f"cannot be read: {caught_error}"  # proves nothing, so keep the file
    if b"%PDF-" not in file_beginning:  # not a PDF at all
        return 1, "PDF header is missing"  # damaged
    return 0, ""  # go on to the full check


# Runs inspect_pdf_file in a helper process and logs the outcome. If the check itself
# fails, the verdict is 2, which never causes deletion.
# What it does and why: Reports whether a PDF is good, damaged, flawed or could not
#   be checked.
# Files used or changed: reads the copy being checked.
#
# IN DETAIL:
# Runs the full PDF check in a helper process and reports the result in words.
# Files and resources involved: reads the PDF.
def validate_source_pdf(file_path, log_label):  # check and log a PDF
    result_status, job_result = run_in_worker_process(
        f"check {log_label}",
        script_settings.PDF_TIMEOUT_SECONDS,
        inspect_pdf_file,
        file_path,
        log_label,
    )  # inspect
    if result_status != "ok":  # the check itself failed
        job_result = {
            "verdict": 2,
            "reason": job_result,
            "sizes": [],
            "text": [],
            "signed": False,
        }  # proves nothing
    if job_result["verdict"] == 1:  # damaged
        write_log_message(
            "WARN", f"DAMAGED PDF '{log_label}': {job_result['reason']}"
        )  # report
    elif job_result["verdict"] == 3:  # readable, but the library complained
        write_log_message(
            "WARN",
            f"FLAWED PDF '{log_label}': {job_result['reason']}. It can still be read, so it is kept",
        )
    elif job_result["verdict"] == 2:  # unchecked
        write_log_message(
            "WARN",
            f"COULD NOT CHECK '{log_label}': {job_result['reason']}. The file is kept, because this does not prove it is damaged",
        )  # report
    else:  # valid
        size_in_bytes = os.path.getsize(file_path)  # file size
        page_details = len(job_result["sizes"])  # page count
        write_log_message(
            "INFO",
            f"GOOD PDF '{log_label}': all checks passed. File {format_bytes(size_in_bytes)}, {page_details} page(s), average {format_bytes(size_in_bytes // page_details)} per page, page sizes: {describe_page_sizes(job_result['sizes'])}",
        )  # report
    return job_result  # findings


# Deals with a PDF that failed a check. Unchecked files are kept and skipped. Damaged
# files are deleted when DELETE_INVALID_PDFS is true, unless they are links, changed or in
# use.
# What it does and why: Decides what happens to a PDF that failed its check: keep
#   and skip it, or delete it if proven damaged.
# Files used or changed: MAY DELETE the damaged PDF from disk when
#   DELETE_INVALID_PDFS is true.
#
# IN DETAIL:
# Decides what happens to a bad PDF: a proven damaged one is deleted if deletion is
# switched on; otherwise it is kept and not uploaded.
# Files and resources involved: may DELETE the PDF.
def handle_invalid_pdf(
    file_path, file_signature, check_verdict
):  # delete or skip a bad PDF
    if check_verdict == 2:  # could not be checked, for example too little memory
        runtime_state.skipped_pdfs[file_path] = file_signature
        write_log_message(
            "WARN",
            f"NOT UPLOADED '{file_path}': it could not be checked (see the reason above). It is kept and retried after a restart or when it changes",
        )
        return
    if (
        check_verdict != 1  # not proven damaged
        or not script_settings.DELETE_INVALID_PDFS  # deletion is off
        or os.path.islink(file_path)  # never delete a link
    ):
        runtime_state.skipped_pdfs[file_path] = (
            file_signature  # leave it until it changes
        )
        write_log_message(
            "WARN",
            f"Left bad PDF '{file_path}' in place (not proven damaged, deletion switched off, or it is a link). It is ignored until it changes",
        )  # report
        return  # keep the file
    if get_file_signature(
        file_path
    ) != file_signature or not is_pdf_finished_downloading(file_path):
        return  # changed or in use; check again later
    try:  # deletion may fail
        remove_file(file_path)  # delete
        forget_status()
    except OSError as caught_error:  # failure
        raise FatalError(f"Failed to delete '{file_path}': {caught_error}.")  # stop
    with git_lock:
        runtime_state.deleted += 1  # count it
    write_log_message(
        "WARN",
        f"DELETED damaged PDF '{file_path}' from disk (DELETE_INVALID_PDFS=true)",
    )  # report


# Compares the number of text characters and a fingerprint of the text on every page,
# before and after compression. Spaces and line breaks are ignored.
# What it does and why: Confirms that no page lost or changed text during
#   compression.
# Files used or changed: uses results already read.
#
# IN DETAIL:
# Checks that every page has exactly the same text before and after compression.
# Files and resources involved: none.
def compare_page_text(
    before_compression, after_compression, log_label
):  # True if every page kept its text
    changed_items = 0
    for page_number, (previous_version, updated_version) in enumerate(
        zip(before_compression, after_compression), 1
    ):
        if previous_version == updated_version:
            check_verdict = "kept"
        else:
            check_verdict = (
                "LOST" if updated_version[0] < previous_version[0] else "CHANGED"
            )
            changed_items += 1
        write_log_message(
            "INFO" if previous_version == updated_version else "WARN",
            f"TEXT '{log_label}' page {page_number}: {previous_version[0]} -> {updated_version[0]} characters ({check_verdict})",
        )
    write_log_message(
        "INFO",
        f"TEXT TOTAL '{log_label}': {sum(character_count for character_count, _ in before_compression)} -> "
        f"{sum(character_count for character_count, _ in after_compression)} characters, {changed_items} page(s) differ",
    )
    return len(before_compression) == len(after_compression) and not changed_items


# Logs each page's estimated size before and after compression, then how the whole file
# splits into page data and everything else.
# What it does and why: Shows where space was saved, page by page.
# Files used or changed: uses results already read.
#
# IN DETAIL:
# Reports how much each page shrank or grew.
# Files and resources involved: none.
def log_page_sizes(
    log_label,
    before_compression,
    after_compression,
    original_size,
    new_size,
    used_amount,
):
    if not before_compression or len(before_compression) != len(after_compression):
        write_log_message("INFO", f"Page sizes of '{log_label}' could not be measured")
        return
    extra_note = "" if used_amount else " (the copy is NOT used; shown for information)"
    for page_number, (previous_version, updated_version) in enumerate(
        zip(before_compression, after_compression), 1
    ):
        size_change = previous_version[0] - updated_version[0]
        if size_change > 0:
            job_result = f"saved {format_bytes(size_change)} ({size_change * 100 // previous_version[0]}%)"
        elif size_change < 0:
            job_result = f"grew by {format_bytes(-size_change)}"
        else:
            job_result = "no change"
        write_log_message(
            "INFO",
            f"PAGE SIZE '{log_label}' page {page_number}/{len(before_compression)}: before {format_bytes(previous_version[0])} "
            f"(images {format_bytes(previous_version[1])}, {previous_version[2]} image(s)) -> after {format_bytes(updated_version[0])} "
            f"(images {format_bytes(updated_version[1])}, {updated_version[2]} image(s)): {job_result}{extra_note}",
        )
    for item_name, page_details, total_amount in (
        ("before", before_compression, original_size),
        ("after", after_compression, new_size),
    ):
        on_pages = sum(pdf_page[0] for pdf_page in page_details)
        write_log_message(
            "INFO",
            f"SIZE BREAKDOWN '{log_label}' {item_name}: file {format_bytes(total_amount)} = pages {format_bytes(on_pages)} "
            f"+ file structure and other data {format_bytes(max(total_amount - on_pages, 0))}",
        )


# Logs what was found inside a PDF before compression.
# What it does and why: Lists what was found inside a PDF before compression.
# Files used or changed: uses results already read.
#
# IN DETAIL:
# Reports what each page contains before compression.
# Files and resources involved: none.
def log_inventory(log_label, file_content):  # what is inside, before compression
    for item_name, current_value in file_content["document"].items():
        write_log_message(
            "INFO", f"CONTENT '{log_label}' {item_name}: {current_value or 'none'}"
        )
    for page_number, pdf_page in enumerate(file_content["pages"], 1):
        page_pictures = ", ".join(
            f"{form_widget}x{height_in_pixels} px"
            for _, form_widget, height_in_pixels in pdf_page["pictures"]
        )
        write_log_message(
            "INFO",
            f"CONTENT '{log_label}' page {page_number}: {sum(pdf_page['words'].values())} word(s), "
            f"{len(pdf_page['pictures'])} picture(s){f' ({page_pictures})' if page_pictures else ''}, "
            f"{pdf_page['drawings']} drawing(s), {len(pdf_page['links'])} link(s), "
            f"{len(pdf_page['comments'])} comment(s), {len(pdf_page['form fields'])} form field(s)",
        )


# Compares the two inventories. Any difference in words, picture count or position,
# drawing count, links, comments, form fields, listed properties, bookmarks or
# attachments fails, as does a visible change in the snapshot. It cannot detect slight
# blurring.
# What it does and why: Confirms words, pictures, links, forms, bookmarks and
#   appearance still match.
# Files used or changed: uses results already read.
#
# IN DETAIL:
# Checks that nothing was lost or changed by compression. If anything differs, the
# original is uploaded instead.
# Files and resources involved: none.
def compare_content(
    before_compression, after_compression, log_label
):  # True if nothing is missing or changed
    if (
        not before_compression
        or not after_compression
        or len(before_compression["pages"]) != len(after_compression["pages"])
    ):
        write_log_message(
            "WARN", f"VERIFY '{log_label}': the contents could not be compared"
        )
        return False
    found_problems = []
    # First compare properties of the whole document, then compare page by page.
    for item_name, current_value in before_compression["document"].items():
        if after_compression["document"][item_name] != current_value:
            found_problems.append(
                f"{item_name} changed: {current_value} -> {after_compression['document'][item_name]}"
            )
    for page_number, (previous_version, updated_version) in enumerate(
        zip(before_compression["pages"], after_compression["pages"]), 1
    ):
        matching_items = []
        if previous_version["words"] != updated_version["words"]:
            missing_words = collections.Counter(
                previous_version["words"]
            ) - collections.Counter(updated_version["words"])
            matching_items.append(
                f"words differ ({sum(missing_words.values())} missing, for example {list(missing_words)[:5]})"
            )
        if [picture_details[0] for picture_details in previous_version["pictures"]] != [
            picture_details[0] for picture_details in updated_version["pictures"]
        ]:
            matching_items.append(
                f"pictures: {len(previous_version['pictures'])} before, {len(updated_version['pictures'])} after, or moved"
            )
        for item_name in ("drawings", "links", "comments", "form fields"):
            if previous_version[item_name] != updated_version[item_name]:
                matching_items.append(f"{item_name} changed")
        changed_squares = count_changed_squares(
            previous_version["look"], updated_version["look"]
        )
        if changed_squares:
            matching_items.append(
                f"the page looks different in {changed_squares} place(s), for example blank text or a missing picture"
            )
        if matching_items:
            found_problems.append(f"page {page_number}: {'; '.join(matching_items)}")
        else:
            write_log_message(
                "INFO",
                f"VERIFY '{log_label}' page {page_number}: OK, words, pictures, drawings, links, comments, form fields and appearance match",
            )
    for problem_text in found_problems:
        write_log_message("WARN", f"VERIFY FAILED '{log_label}': {problem_text}")
    if not found_problems:
        write_log_message(
            "INFO",
            f"VERIFY '{log_label}': everything checked is still there, including title and bookmarks",
        )
    return not found_problems


# Makes and checks a compressed copy, retrying after failures. Returns 0 for a good
# copy, 1 when every attempt gave a bad copy, 2 when time or memory ran out, and 3 when
# the copy lost or changed content, so the original must be used.
# What it does and why: Tries compression several times and accepts only a copy that
#   passes every check.
# Files used or changed: writes and removes output.pdf in .git/auto-sync-tmp.
#
# IN DETAIL:
# Compresses a PDF and verifies the copy, trying again if needed. The answer is 0 for a
# good copy, 1 for bad copies every time, 2 for out of time or memory and 3 when content
# would change.
# Files and resources involved: writes the temporary output copy.
def compress_with_retries(
    source_path, output_path, source_details, log_label
):  # 0, 1, 2 or 3
    ran_out_of_resources = False  # True once any attempt ran out of time or memory
    retry_delay = get_first_retry_delay()
    # Each attempt starts from the same untouched copy. A copy is accepted only after it
    # passes the same checks as the original and its contents match.
    for attempt_number in range(1, script_settings.MAX_COMPRESSION_ATTEMPTS + 1):
        remove_file(output_path)  # remove a previous copy
        result_status, _ = run_in_worker_process(
            f"compress {log_label}",
            script_settings.COMPRESSION_TIMEOUT_SECONDS,
            compress_pdf,
            source_path,
            output_path,
            script_settings.PDF_IMAGE_DPI,
            script_settings.PDF_IMAGE_QUALITY,
        )  # compress in a worker
        if result_status == "ok":
            log_step(log_label, "verifying the smaller copy of")
            compressed_copy = validate_source_pdf(
                output_path, f"{log_label} compressed"
            )
            if (
                compressed_copy["verdict"] == 0
                and compressed_copy["sizes"] == source_details["sizes"]
            ):
                source_details["copy_bytes"] = compressed_copy[
                    "bytes"
                ]  # for the size report
                same_text = compare_page_text(
                    source_details["text"], compressed_copy["text"], log_label
                )
                same_content = compare_content(
                    source_details.get("content"),
                    compressed_copy.get("content"),
                    log_label,
                )
                if same_text and same_content:
                    return 0  # good copy
                new_size = os.path.getsize(output_path)
                log_page_sizes(
                    log_label,
                    source_details["bytes"],
                    compressed_copy["bytes"],
                    os.path.getsize(source_path),
                    new_size,
                    False,
                )
                remove_file(output_path)
                return 3  # text differs; repeating would give the same result
            ran_out_of_resources |= (
                compressed_copy["verdict"] == 2
            )  # the check itself could not finish
        else:
            ran_out_of_resources |= result_status in ("timeout", "killed")
        write_log_message(
            "WARN",
            f"Compression attempt {attempt_number} of {script_settings.MAX_COMPRESSION_ATTEMPTS} gave no usable copy of '{log_label}' (failed, damaged, or page sizes differ)",
        )  # report
        if attempt_number < script_settings.MAX_COMPRESSION_ATTEMPTS:
            wait_before_retry(retry_delay)  # memory may be free again later
            retry_delay = get_next_retry_delay(retry_delay)
    remove_file(output_path)  # leave no bad copy
    return (
        2 if ran_out_of_resources else 1
    )  # only clearly bad copies count against the file


# Waits until a file or folder is really written to the disk.
# What it does and why: Waits until data is safely on the disk before relying on it.
# Files used or changed: the file or folder given.
#
# IN DETAIL:
# Forces data out of memory onto the disk, so that a power failure cannot leave half a
# file.
# Files and resources involved: the given file or folder.
def flush_to_disk(file_path):
    if sys.platform == "win32":
        if os.path.isdir(file_path):
            return  # Windows cannot flush a folder
        file_handle = os.open(file_path, os.O_RDWR)  # flushing needs write access
    else:
        file_handle = os.open(file_path, os.O_RDONLY)
    try:
        os.fsync(file_handle)
    finally:
        os.close(file_handle)


# Copies the compressed file next to the repository data, verifies the copy byte by
# byte, confirms the original is unchanged and then renames the copy over it. On the
# same filesystem the rename is a single step, so a crash leaves either the old or the
# new file.
# What it does and why: Swaps your original PDF for the checked smaller copy.
# Files used or changed: REPLACES the original PDF through a temporary file in
#   .git/auto-sync-tmp.
#
# IN DETAIL:
# Swaps your PDF for the smaller copy in one step, after comparing the bytes and
# confirming the original has not changed.
# Files and resources involved: REPLACES your PDF.
def replace_original_atomically(
    compressed_path, target_path, expected_signature
):  # one rename
    staging_path = ""  # not created yet
    log_step(target_path, "replacing the original of")
    try:  # leave the original alone on errors
        file_handle, staging_path = tempfile.mkstemp(
            prefix="replace.", dir=runtime_state.staging_directory
        )  # new file
        os.close(file_handle)  # only the name is needed
        if (
            os.stat(runtime_state.staging_directory).st_dev
            != os.lstat(target_path).st_dev
        ):  # other disk
            write_log_message(
                "WARN",
                f"'{target_path}' is on another disk than .git, so replacing it is not done in one safe step",
            )  # warn
        write_log_message(
            "DEBUG",
            f"Copying the compressed PDF to {staging_path} and comparing it byte by byte before using it",
        )
        # First put the new version beside the repository under a temporary name and
        # compare it byte by byte.
        shutil.copyfile(compressed_path, staging_path)  # copy the content
        if sys.platform != "win32":  # a read-only copy could not be flushed there
            shutil.copymode(target_path, staging_path)  # copy the permissions
        if not filecmp.cmp(compressed_path, staging_path, shallow=False):
            write_log_message(
                "WARN",
                f"NOT REPLACED '{target_path}': the staged copy differs from the compressed file",
            )
            return False  # keep the original
        if get_file_signature(target_path) != expected_signature:  # original changed
            write_log_message(
                "WARN",
                f"NOT REPLACED '{target_path}': the original changed while it was being compressed",
            )  # report
            return False  # keep it
        write_log_message(
            "DEBUG", f"Replacing {target_path} with the checked, smaller copy"
        )
        # Only then rename it over the original. A rename happens completely or not at
        # all.
        flush_to_disk(staging_path)  # the data must be on disk before the rename
        if os.stat(staging_path).st_dev == os.lstat(target_path).st_dev:
            os.replace(staging_path, target_path)  # rename over the original
        else:  # another disk: not a single step (warned above)
            shutil.move(staging_path, target_path)
        flush_to_disk(os.path.dirname(target_path) or ".")  # and so must the rename
        return True  # replaced
    except OSError as caught_error:  # file system failure
        write_log_message(
            "WARN",
            f"NOT REPLACED '{target_path}', original left untouched: {caught_error}",
        )  # report
        return False  # original untouched
    finally:  # in every case
        if staging_path:  # a file was created
            remove_file(staging_path)  # remove any leftover


# Compresses a blank one-page PDF. If even that fails, the library or system is at fault
# and the script stops before deleting anything.
# What it does and why: Tries a blank PDF to see whether the library itself is
#   broken before blaming your file.
# Files used or changed: creates and removes temporary files.
#
# IN DETAIL:
# Before a PDF is blamed and deleted, proves that the compressor itself works.
# Files and resources involved: temporary folder.
def test_compressor():  # prove the library works before deleting
    write_log_message(
        "DEBUG",
        "A PDF failed to compress several times. Testing the compressor on a blank PDF before blaming the file",
    )
    with tempfile.TemporaryDirectory(dir=runtime_state.work_directory) as folder_path:
        compress_blank_pdf(folder_path)


# In more detail: A blank page is the simplest possible input, so a failure here
#   points at the library and not at your files.
#
# IN DETAIL:
# Creates and compresses an empty page as that proof.
# Files and resources involved: temporary folder.
def compress_blank_pdf(folder_path):
    source_path = os.path.join(folder_path, "selftest.pdf")
    with git_lock, pymupdf.open() as pdf_document:  # PyMuPDF is not thread safe
        pdf_document.new_page()  # one blank page
        pdf_document.save(source_path)  # write it
    result_status, _ = run_in_worker_process(
        "self test",
        script_settings.PDF_TIMEOUT_SECONDS,
        compress_pdf,
        source_path,
        source_path + ".out",
        script_settings.PDF_IMAGE_DPI,
        script_settings.PDF_IMAGE_QUALITY,
    )  # compress it
    if result_status != "ok":  # even this failed
        raise FatalError("PyMuPDF itself is failing; no PDF was deleted.")  # stop


# The full treatment of one PDF: quick check, private copy, health check, inventory,
# compression, verification, replacement and staging. It decides whether the file is
# compressed, kept as it is, skipped or deleted. A failed compression never deletes a
# file while a memory limit is active.
# What it does and why: Gives one PDF its own scratch folder and removes it
#   afterwards.
# Files used or changed: a folder in .git/auto-sync-tmp.
#
# IN DETAIL:
# Gives one PDF its own temporary folder and processes it there.
# Files and resources involved: temporary folder.
def compress_and_stage_pdf(file_path, job_position):  # process one PDF
    with tempfile.TemporaryDirectory(dir=runtime_state.work_directory) as folder_path:
        process_pdf_in_folder(
            file_path, job_position, folder_path
        )  # the folder is then removed


# What it does and why: Takes one PDF through checking, compression, verification
#   and staging.
# Files used or changed: reads your PDF; may replace or delete it; stages it in
#   .git/index.
#
# IN DETAIL:
# Handles one PDF from start to finish: quick check, private copy, full check,
# compression, verification, replacement and staging.
# Files and resources involved: may replace or delete the PDF, writes .git.
def process_pdf_in_folder(file_path, job_position, job_directory):
    input_path = os.path.join(job_directory, "input.pdf")  # private copy
    output_path = os.path.join(job_directory, "output.pdf")  # result
    file_signature = get_file_signature(file_path)  # state before work
    if file_signature is None:
        return  # removed before work began
    original_size = file_signature[1]  # size before
    write_log_message(
        "INFO",
        f"===== PDF {job_position} '{file_path}' ({format_bytes(original_size)}): check, compress, check the copy, replace, stage =====",
    )  # announce
    # Stage 1, quick check. It is cheap and avoids giving an obviously broken file to
    # the PDF library.
    check_verdict, failure_reason = validate_pdf_before_opening(
        file_path
    )  # quick check
    if check_verdict != 0:  # failed
        write_log_message(
            "WARN", f"Quick check of '{file_path}' failed: {failure_reason}"
        )  # report
        handle_invalid_pdf(file_path, file_signature, check_verdict)  # delete or skip
        return  # never open it
    try:  # always remove the temporary files
        write_log_message(
            "DEBUG",
            f"Making a private copy of '{file_path}' to work on; the original is not touched yet",
        )
        # Stage 2, private copy. All reading and compression uses this copy, so a
        # problem cannot harm your original.
        log_step(file_path, "copying")
        shutil.copyfile(file_path, input_path)  # never read the live file
        if (
            not filecmp.cmp(file_path, input_path, shallow=False)
            or get_file_signature(file_path) != file_signature
        ):
            write_log_message(
                "WARN",
                f"'{file_path}' changed while being copied; it will be handled later",
            )
            return
        # Stage 3, full check of every page and object.
        log_step(file_path, "checking for damage")
        source_details = validate_source_pdf(input_path, file_path)  # full check
        # A flawed but readable PDF is uploaded exactly as it is, because rewriting it
        # could lose content.
        if source_details["verdict"] == 3:  # keep the exact original: no compression
            if get_file_signature(file_path) != file_signature:
                return  # changed meanwhile; look again later
            if original_size > script_settings.GITHUB_MAX_FILE_BYTES:
                exclude_oversized_file(file_path)
                with git_lock:
                    runtime_state.oversized += 1
                runtime_state.skipped_pdfs[file_path] = file_signature
                return
            if source_details.get(
                "blank"
            ):  # probably a broken download: keep, do not upload
                runtime_state.skipped_pdfs[file_path] = file_signature
                write_log_message(
                    "WARN",
                    f"NOT UPLOADED '{file_path}': it has errors and empty page(s) {source_details['blank'][:20]}. "
                    "It is kept on disk; download it again",
                )
                return
            with git_lock:
                runtime_state.kept += 1
            with git_lock:
                runtime_state.bytes_before += original_size
            with git_lock:
                runtime_state.bytes_after += original_size
            write_log_message(
                "INFO", f"KEPT ORIGINAL '{file_path}': uploading it unchanged"
            )
            stage_paths([file_path], f"Failed to stage '{file_path}'.")
            return
        if source_details["verdict"] != 0:  # not usable
            handle_invalid_pdf(
                file_path, file_signature, source_details["verdict"]
            )  # delete or skip
            return
        final_size = original_size  # unless replaced
        if source_details["signed"]:  # compressed like any other PDF
            write_log_message(
                "WARN",
                f"'{file_path}' is digitally signed; compressing it makes the signature invalid",
            )
        if "content" in source_details:
            log_inventory(file_path, source_details["content"])
        # Stage 4, compress the private copy and verify the result.
        log_step(file_path, "compressing")
        job_result = compress_with_retries(
            input_path, output_path, source_details, file_path
        )
        # Compression can take a long time. If you or a download changed the file
        # meanwhile, the result is out of date and is thrown away.
        if get_file_signature(file_path) != file_signature:  # changed meanwhile
            write_log_message(
                "WARN",
                f"'{file_path}' changed while being processed; it will be handled again later",
            )
            return
        # Never delete a file when the real cause may be a shortage of memory.
        if job_result == 1 and (get_memory_budget_megabytes() or not IS_LINUX):
            write_log_message(
                "WARN",
                f"'{file_path}': the failure may be caused by a lack of memory. The file is NOT deleted",
            )
            job_result = 2
        if job_result == 1:  # bad on every attempt
            verify_free_disk_space()  # a full disk must not cause deletion
            test_compressor()  # nor a broken library
            handle_invalid_pdf(file_path, file_signature, 1)  # give up on this PDF
            return
        if job_result == 2:  # out of time or memory: do not upload it uncompressed
            runtime_state.skipped_pdfs[file_path] = (
                file_signature  # retried after restart
            )
            write_log_message(
                "WARN",
                f"NOT UPLOADED '{file_path}': compression did not succeed within the time and memory limits. It is retried after a restart or when the file changes",
            )
            return
        compressed_signature = (
            get_file_signature(output_path) if job_result == 0 else None
        )
        if "copy_bytes" in source_details and job_result in (0, 3):
            copy_signature = get_file_signature(output_path)
            if copy_signature:  # result 3 has already removed the copy
                new_size = copy_signature[1]
                log_page_sizes(
                    file_path,
                    source_details["bytes"],
                    source_details["copy_bytes"],
                    original_size,
                    new_size,
                    job_result == 0 and new_size < original_size,
                )
        # Stage 5, choose which version to keep: the original if content would change or
        # nothing is saved, otherwise the smaller copy.
        if job_result == 3:  # the original is uploaded so no text is lost
            write_log_message(
                "WARN",
                f"KEPT ORIGINAL '{file_path}': compression would have changed or lost something (see the lines above), so the original is uploaded",
            )
        elif compressed_signature[1] >= original_size:  # no usable gain
            write_log_message(
                "INFO",
                f"KEPT ORIGINAL '{file_path}': the compressed copy ({format_bytes(compressed_signature[1])}) is not smaller",
            )
        elif replace_original_atomically(output_path, file_path, file_signature):
            final_size = compressed_signature[1]  # new size
            with git_lock:
                runtime_state.compressed += 1  # count it
            write_log_message(
                "INFO",
                f"COMPRESSED '{file_path}': {format_bytes(original_size)} -> {format_bytes(final_size)}, saved {format_bytes(original_size - final_size)} ({(original_size - final_size) * 100 // original_size}%)",
            )
        else:  # replacement failed; try again later
            return
    finally:
        remove_file(input_path)  # free the space as soon as possible
        remove_file(output_path)
    with git_lock:
        runtime_state.kept += final_size == original_size  # count unchanged files
    with git_lock:
        runtime_state.bytes_before += original_size  # totals
    with git_lock:
        runtime_state.bytes_after += final_size
    if final_size > script_settings.GITHUB_MAX_FILE_BYTES:  # too large to upload
        exclude_oversized_file(file_path)  # ignore it
        with git_lock:
            runtime_state.oversized += 1  # count it
        runtime_state.skipped_pdfs[file_path] = get_file_signature(
            file_path
        )  # leave it
        return
    # Stage 6, add the final version to the next commit. This also marks the PDF as
    # done.
    stage_paths([file_path], f"Failed to stage '{file_path}'.")  # mark as processed


# ---------------- PDFs that need more memory ----------------


# Location of the saved list, inside the Git folder so that it is never committed.
# In more detail: The list lives inside .git, so it is never committed or uploaded.
#
# IN DETAIL:
# Gives the location of the list of PDFs that need more memory.
# Files and resources involved: none.
def get_memory_list_path():  # inside .git, so it is never committed
    return os.path.join(runtime_state.repository.controldir(), "auto-sync-memory.json")


# Reads the saved list of PDFs that need more memory. A missing or unreadable file gives
# an empty list.
# What it does and why: Reads which PDFs earlier needed more memory.
# Files used or changed: reads .git/auto-sync-memory.json.
#
# IN DETAIL:
# Reads that list.
# Files and resources involved: reads .git/auto-sync-memory.json.
def load_memory_list():  # path -> {"tried_mb", "bytes"}
    try:
        with open(get_memory_list_path()) as list_file:
            return json.load(list_file)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as caught_error:
        write_log_message("WARN", f"Cannot read the saved memory list: {caught_error}")
        return {}


# Writes the list to a new file and renames it over the old one. A failure is only
# logged.
# What it does and why: Saves which PDFs need more memory, for the next run.
# Files used or changed: writes .git/auto-sync-memory.json.
#
# IN DETAIL:
# Writes that list safely.
# Files and resources involved: writes .git/auto-sync-memory.json.
def save_memory_list(memory_entries):  # a failure only affects this report
    temporary_path = get_memory_list_path() + ".new"
    try:
        with open(temporary_path, "w") as list_file:
            json.dump(memory_entries, list_file, indent=2)
        os.replace(temporary_path, get_memory_list_path())
    except OSError as caught_error:
        write_log_message("WARN", f"Cannot save the memory list: {caught_error}")


# Builds the log text for one entry. The limit that failed is a lower bound, and the
# suggested value is simply double it.
# In more detail: The suggested limit is only a starting point, because the true
#   need is unknown.
#
# IN DETAIL:
# Explains how much memory a PDF needs at least and which setting to try.
# Files and resources involved: none.
def describe_memory_need(file_path, list_entry):
    tried_megabytes = list_entry["tried_mb"]
    return (
        f"'{file_path}' ({format_bytes(list_entry['bytes'])}): needs MORE than {tried_megabytes} MB for one PDF job. "
        f"The exact amount is unknown; try PDF_MEMORY_LIMIT_MB={tried_megabytes * 2}"
    )


# After one PDF has been processed, adds it to the list if it was skipped for lack of
# memory, or removes it once it succeeds.
# What it does and why: Adds or removes a PDF from the needs-more-memory list.
# Files used or changed: reads and writes .git/auto-sync-memory.json.
#
# IN DETAIL:
# After a PDF was processed, adds it to the list or removes it.
# Files and resources involved: writes .git/auto-sync-memory.json.
@with_git_lock
def update_memory_list(file_path):  # after one PDF was processed
    memory_entries = load_memory_list()
    file_signature = get_file_signature(file_path)
    if (
        thread_local.memory_failed_mb is not None
        and file_path in runtime_state.skipped_pdfs
        and file_signature
    ):
        tried_megabytes = thread_local.memory_failed_mb
        tried_megabytes = max(
            tried_megabytes, memory_entries.get(file_path, {}).get("tried_mb", 0)
        )
        memory_entries[file_path] = {
            "tried_mb": tried_megabytes,
            "bytes": file_signature[1],
        }
        write_log_message(
            "WARN",
            f"NEEDS MORE MEMORY: {describe_memory_need(file_path, memory_entries[file_path])}",
        )
    elif file_path not in runtime_state.skipped_pdfs and file_path in memory_entries:
        del memory_entries[file_path]  # it was processed this time
        write_log_message(
            "INFO",
            f"'{file_path}' was processed; removed from the needs-more-memory list",
        )
    else:
        return
    save_memory_list(memory_entries)


# Shows the list at every start and forgets entries whose files no longer exist.
# What it does and why: Shows PDFs still waiting for more memory.
# Files used or changed: reads and may rewrite .git/auto-sync-memory.json.
#
# IN DETAIL:
# At startup, reminds you which PDFs are still not uploaded for lack of memory.
# Files and resources involved: reads and may write the memory list.
def log_memory_list():  # shown at every start
    saved_bytes = load_memory_list()
    memory_entries = {
        file_path: list_entry
        for file_path, list_entry in saved_bytes.items()
        if os.path.isfile(file_path)
    }
    if memory_entries != saved_bytes:  # forget files that are gone
        save_memory_list(memory_entries)
    write_log_message("INFO", "===== PDFs THAT NEED MORE MEMORY =====")
    if not memory_entries:
        write_log_message("INFO", "None recorded")
    else:
        memory_budget = get_memory_budget_megabytes()
        write_log_message(
            "WARN",
            f"{len(memory_entries)} PDF(s) are NOT uploaded yet. Each PDF job may now use: {f'{memory_budget} MB' if memory_budget else 'no limit'}. They are tried again in this run",
        )
        for file_path, list_entry in sorted(memory_entries.items()):
            write_log_message("WARN", describe_memory_need(file_path, list_entry))
    write_log_message("INFO", "===== END OF LIST =====")


# Prepares one scan worker: Ctrl+C is left to the main process.
# In more detail: Prepares a helper process of the empty-page check.
#
# IN DETAIL:
# Prepares a helper process for the empty-page check.
# Files and resources involved: none.
def start_blank_worker():
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    sys.stdout.reconfigure(errors="backslashreplace")
    pymupdf.TOOLS.mupdf_display_errors(False)


# Draws every page of one PDF. Returns (path, empty page numbers, error text).
# What it does and why: Looks for pages with nothing visible in one PDF.
# Files used or changed: reads that PDF only.
#
# IN DETAIL:
# Draws each page of one PDF and reports the pages that are completely white.
# Files and resources involved: reads the PDF.
def find_blank_pages(file_path):
    try:
        with pymupdf.open(file_path, filetype="pdf") as pdf_document:
            blank_page_numbers = [
                pdf_page.number + 1
                for pdf_page in pdf_document
                if min(pdf_page.get_pixmap(dpi=36, colorspace=pymupdf.csGRAY).samples)
                > 250  # every pixel is white or nearly white
            ]
        return file_path, blank_page_numbers, ""
    except MemoryError:
        return file_path, None, "not enough memory"
    except Exception as caught_error:
        return file_path, None, f"cannot be read: {caught_error}"
    finally:
        pymupdf.TOOLS.store_shrink(100)  # free the library's cache


# Checks new and changed PDFs for empty pages, several at once. Results are saved in .git, so
# later starts skip unchanged files. It only reports.
# What it does and why: Draws every page of new or changed PDFs and reports empty
#   ones; it only reports.
# Files used or changed: reads those PDFs; writes .git/auto-sync-blank.json.
#
# IN DETAIL:
# At startup, looks for empty pages in new or changed PDFs, which often mean a broken
# download. Results are remembered so unchanged files are not checked again.
# Files and resources involved: reads PDFs, writes .git/auto-sync-blank.json.
def scan_for_blank_pages(repository_root):
    cache_path = os.path.join(
        runtime_state.repository.controldir(), "auto-sync-blank.json"
    )
    try:
        with open(cache_path) as cache_file:
            previous_version = json.load(cache_file)
    except (OSError, ValueError):
        previous_version = {}
    result_cache, pending_items, file_signatures = {}, [], {}
    matching_items = 0

    #
    # IN DETAIL:
    # Warns about the empty pages found in one PDF.
    # Files and resources involved: none.
    def report_blank_pages(file_path, blank_page_numbers):
        write_log_message(
            "WARN",
            f"BLANK PAGES '{os.path.relpath(file_path, repository_root)}': {len(blank_page_numbers)} empty page(s): {blank_page_numbers[:20]}",
        )

    for item_name in sorted(get_changed_pdfs()):  # unchanged PDFs are not checked
        file_path = os.path.join(repository_root, item_name)
        file_signature = get_file_signature(file_path)
        if file_signature is None:
            continue
        file_signatures[file_path] = list(file_signature)
        list_entry = previous_version.get(item_name)
        if list_entry and list_entry[0] == list(
            file_signature
        ):  # unchanged since last check
            result_cache[item_name] = list_entry
            if list_entry[1]:
                matching_items += 1
                report_blank_pages(file_path, list_entry[1])
        else:
            pending_items.append(file_path)

    #
    # IN DETAIL:
    # Saves the results found so far, so an interruption does not lose them.
    # Files and resources involved: writes .git/auto-sync-blank.json.
    def save_blank_page_results():
        try:
            with open(cache_path + ".new", "w") as cache_file:
                json.dump(result_cache, cache_file)
            os.replace(cache_path + ".new", cache_path)
        except OSError as caught_error:
            write_log_message(
                "WARN", f"Cannot save the blank page results: {caught_error}"
            )

    write_log_message(
        "INFO",
        f"Blank page check: {len(pending_items)} PDF(s) to look at, {len(result_cache)} already known",
    )
    if pending_items:
        worker_count = min(
            decide_worker_count("blank page check", 512), len(pending_items)
        )
        # largest first, so one big file does not run alone at the end
        pending_items.sort(
            key=lambda file_path: file_signatures[file_path][1], reverse=True
        )
        process_context = multiprocessing.get_context("spawn")
        with process_context.Pool(
            worker_count, start_blank_worker, maxtasksperchild=20
        ) as process_pool:
            scan_results = process_pool.imap_unordered(find_blank_pages, pending_items)
            try:
                for finished_count in range(1, len(pending_items) + 1):
                    give_up_time = time.monotonic() + 1800
                    while True:  # short waits, so Ctrl+C also works on Windows
                        try:
                            file_path, blank_page_numbers, caught_error = (
                                scan_results.next(timeout=1)
                            )
                            break
                        except multiprocessing.TimeoutError:
                            if time.monotonic() > give_up_time:
                                raise
                    shown_text = os.path.relpath(file_path, repository_root).replace(
                        os.sep, "/"
                    )
                    write_log_message(
                        "INFO",
                        f"BLANK CHECK {finished_count}/{len(pending_items)} done: '{shown_text}'",
                    )
                    if blank_page_numbers is None:
                        write_log_message(
                            "WARN", f"BLANK CHECK '{shown_text}': {caught_error}"
                        )
                        continue
                    result_cache[shown_text] = [
                        file_signatures[file_path],
                        blank_page_numbers,
                    ]
                    if blank_page_numbers:
                        matching_items += 1
                        report_blank_pages(file_path, blank_page_numbers)
                    if finished_count % 10 == 0:
                        save_blank_page_results()
            except multiprocessing.TimeoutError:
                write_log_message(
                    "WARN",
                    "Blank page check: no result for 30 minutes; skipping the rest",
                )
            finally:
                save_blank_page_results()  # keeps progress, also after Ctrl+C
    write_log_message(
        "INFO",
        f"Blank page check done: {len(file_signatures)} PDF(s), {matching_items} with empty pages",
    )


# ---------------- Commit and push ----------------


# Returns the staged file count, staged bytes and seconds since the last push.
# In more detail: The three figures that decide when to commit: file count, size and
#   time.
#
# IN DETAIL:
# Collects how many files are staged, their size and the time since the last commit.
# Files and resources involved: reads .git.
def get_batch_figures():  # (staged files, staged bytes, seconds since last push)
    return (
        count_staged_files(),
        count_staged_bytes(),
        get_current_time() - runtime_state.last_push,
    )


# True as soon as any one push limit is reached: number of files, size or time.
# What it does and why: Decides whether the file count, size or time limit means it
#   is time to commit.
# Files used or changed: none.
#
# IN DETAIL:
# Decides whether to commit now. Reaching the file limit, the size limit or the time
# limit is enough.
# Files and resources involved: none.
def is_batch_ready(
    files_involved, size_in_bytes, age_seconds
):  # has a push limit been reached?
    if (
        files_involved < script_settings.MAX_BATCH_SIZE
        and size_in_bytes < script_settings.MAX_BATCH_BYTES
        and age_seconds < script_settings.MAX_SECONDS_BETWEEN_PUSHES
    ):
        write_log_message(
            "DEBUG",
            f"Not pushing yet: {files_involved}/{script_settings.MAX_BATCH_SIZE} file(s), {format_bytes(size_in_bytes)}/{format_bytes(script_settings.MAX_BATCH_BYTES)}, "
            f"{age_seconds}/{script_settings.MAX_SECONDS_BETWEEN_PUSHES}s since last push; any one limit starts a push",
        )
        return False  # wait
    write_log_message(
        "INFO",
        f"Time to push: {files_involved} file(s) (limit {script_settings.MAX_BATCH_SIZE}), {format_bytes(size_in_bytes)} (limit {format_bytes(script_settings.MAX_BATCH_BYTES)}), {format_duration(age_seconds)} since last push (limit {format_duration(script_settings.MAX_SECONDS_BETWEEN_PUSHES)})",
    )
    return True


# Stages the other changes that fit in the current batch.
# What it does and why: Stages non-PDF changes and deletions as they are.
# Files used or changed: changes .git/index.
#
# IN DETAIL:
# Adds changed files that are not PDFs, and deletions, to the next commit.
# Files and resources involved: writes .git.
@with_git_lock
def stage_other_changed_files():  # stage everything else
    free_slots = (
        script_settings.MAX_BATCH_SIZE - count_staged_files() - len(active_pdf_jobs)
    )
    if free_slots <= 0:  # batch full
        return  # nothing to do
    file_paths = list_other_changed_files(
        free_slots, script_settings.MAX_BATCH_BYTES - count_staged_bytes()
    )  # choose
    if not file_paths:  # none
        return  # nothing to do
    write_log_message(
        "INFO", f"Staging {len(file_paths)} non-PDF change(s) and deletion(s)"
    )  # announce
    stage_paths(file_paths, "Failed to stage additional files.")  # stage them


# Makes sure commits can be signed with a name and email, before any slow work starts.
# For each of the two: a GIT_USER_NAME / GIT_USER_EMAIL environment variable wins;
# otherwise the value already in the Git configuration; otherwise the built-in default;
# and if that is empty, the script asks in the terminal. New values are saved in this repository's .git/config only, so the global
# Git settings stay as they are. Without a terminal (for example as a service) there
# is nobody to ask, so the script stops and names the variable to set.
# What it does and why: Makes sure commits have an author name and email.
# Files used or changed: may change .git/config.
#
# IN DETAIL:
# Makes sure Git has a name and email for commits, asking you if necessary.
# Files and resources involved: may write .git/config.
def ensure_identity():
    for entry_key, setting_variable, prompt_question in (
        ("name", "GIT_USER_NAME", "Your name for Git commits: "),
        ("email", "GIT_USER_EMAIL", "Your email for Git commits: "),
    ):
        current_value = getattr(script_settings, setting_variable).strip()
        # A variable you set wins. The built-in default is used only when Git has
        # no value of its own, so nobody's existing identity is replaced by it.
        if setting_variable not in os.environ and get_config_value(
            (b"user",), entry_key.encode()
        ):
            continue
        if not current_value:
            if not sys.stdin.isatty():
                raise FatalError(
                    f"Git has no user.{entry_key}. Set {setting_variable} and run again."
                )
            while not current_value:  # ask again after an empty answer
                try:
                    current_value = input(prompt_question).strip()
                except EOFError:
                    raise FatalError(f"No user.{entry_key} was entered.")
        if any(typed_character in current_value for typed_character in "<>\n\0"):
            raise FatalError(f"user.{entry_key} must not contain < > or line breaks.")
        git_config = runtime_state.repository.get_config()  # this repository only
        git_config.set(
            (b"user",),
            entry_key.encode(),
            current_value.encode("utf-8", "surrogateescape"),
        )
        git_config.write_to_path()
        write_log_message(
            "INFO", f"Saved user.{entry_key} = '{current_value}' in .git/config"
        )


# Returns the author text "Name <email>" from the Git configuration and stops if either
# is missing.
# In more detail: Git requires an author name and email on every commit.
#
# IN DETAIL:
# Reads the name and email used in commits.
# Files and resources involved: reads Git configuration.
def get_identity():  # "Name <email>" from the Git configuration
    item_name = get_config_value((b"user",), b"name")
    email_address = get_config_value((b"user",), b"email")
    if not item_name or not email_address:
        raise FatalError("Set user.name and user.email in your Git configuration.")
    return f"{item_name} <{email_address}>".encode()


# Commits everything staged, with a message giving the file count and the UTC time.
# What it does and why: Records all staged changes as one commit on this computer;
#   nothing is uploaded yet.
# Files used or changed: writes Git objects and moves the branch in .git.
#
# IN DETAIL:
# Saves the staged files as a commit on this computer. Nothing is uploaded by this step.
# Files and resources involved: writes .git.
@with_git_lock
def commit_staged_batch():  # record the batch
    forget_status()  # the message must list exactly what is committed
    file_paths = get_paths_with_status(STAGED_ANY)  # staged files
    time_text = time.strftime(
        "%Y-%m-%d %H:%M:%S UTC", time.gmtime()
    )  # current UTC time
    log_text = (
        f"Auto-sync commit ({len(file_paths)} files) - {time_text}"  # commit message
    )
    for file_path in file_paths:  # each file
        write_log_message("DEBUG", f"This commit includes: {file_path}")  # list it
    commit_identity = get_identity()
    write_log_message(
        "INFO",
        f"I am now saving the staged files as a commit on this computer. Commit message: {log_text}",
    )
    try:
        commit_id = runtime_state.repository.get_worktree().commit(
            message=log_text.encode(), author=commit_identity, committer=commit_identity
        )
    except Exception as caught_error:
        raise FatalError(f"Git commit failed: {caught_error}")
    forget_status()
    write_log_message(
        "INFO",
        f"Commit {commit_id.decode()[:7]} was created on this computer. It is NOT pushed to the remote yet; the upload thread will push it next.",
    )


# Returns every file of a commit as path -> (mode, object id).
# In more detail: Lists the files a commit contains, to find what changed between
#   two commits.
#
# IN DETAIL:
# Lists every file recorded in one commit.
# Files and resources involved: reads .git.
def get_tree_files(commit_id):  # path -> (mode, object id) of one commit
    object_store = runtime_state.repository.object_store
    tree_id = runtime_state.repository[commit_id].tree
    return {
        tree_entry.path: (tree_entry.mode, tree_entry.sha)
        for tree_entry in iter_tree_contents(object_store, tree_id)
    }


# Re-creates one local commit on top of a newer one, file by file. It stops if both
# sides changed the same file differently. The tree must be written with the
# repository's object format.
# What it does and why: Rebuilds one local commit on a newer base and stops on a
#   conflict.
# Files used or changed: writes Git objects in .git.
#
# IN DETAIL:
# Rebuilds one of your unpushed commits on top of newer remote commits. It stops if both
# sides changed the same file differently.
# Files and resources involved: writes .git.
def replay_commit(commit_id, newest_commit):  # the commit's changes on top of tip
    git_repository = runtime_state.repository
    original_commit = git_repository[commit_id]
    base_files = get_tree_files(original_commit.parents[0])
    local_commit_files, remote_files = get_tree_files(commit_id), get_tree_files(
        newest_commit
    )
    merged_files = dict(remote_files)
    # Compare three versions of each file: before your commit, after your commit, and
    # the newest remote version. Only a file changed differently on both sides is a
    # conflict.
    for file_path in base_files.keys() | local_commit_files.keys():
        if base_files.get(file_path) == local_commit_files.get(file_path):
            continue  # this commit did not change it
        if remote_files.get(file_path) not in (
            base_files.get(file_path),
            local_commit_files.get(file_path),
        ):
            raise FatalError("Rebase conflict while pulling; a person must resolve it.")
        if file_path in local_commit_files:
            merged_files[file_path] = local_commit_files[file_path]
        else:
            merged_files.pop(file_path, None)
    if merged_files == remote_files:
        return newest_commit  # already upstream
    new_commit = Commit()
    new_commit.tree = commit_tree(
        git_repository.object_store,
        [
            (file_path, object_id, file_mode)
            for file_path, (file_mode, object_id) in merged_files.items()
        ],
        git_repository.object_format,  # without this, the tree id is SHA-1
    )
    new_commit.parents = [newest_commit]
    new_commit.author = original_commit.author
    new_commit.author_time = original_commit.author_time
    new_commit.author_timezone = original_commit.author_timezone
    new_commit.committer = get_identity()
    new_commit.commit_time = get_current_time()
    new_commit.commit_timezone = 0
    new_commit.message = original_commit.message
    git_repository.object_store.add_object(new_commit)
    return new_commit.get_id(git_repository.object_format)


# Makes the folder and index match the rebased commit. It first refuses to continue if
# an incoming change would overwrite uncommitted work.
# What it does and why: Brings your folder in line with downloaded commits without
#   overwriting uncommitted work.
# Files used or changed: may write or delete working files and .git/index.
#
# IN DETAIL:
# Brings your folder up to date with incoming commits and refuses to overwrite anything
# you have edited but not committed.
# Files and resources involved: changes your files.
def update_working_files(old_id, new_id):  # like a checkout that never loses edits
    git_repository = runtime_state.repository
    previous_version, updated_version = get_tree_files(old_id), get_tree_files(new_id)
    changed_items = sorted(
        changed_file_path
        for changed_file_path in previous_version.keys() | updated_version.keys()
        if previous_version.get(changed_file_path)
        != updated_version.get(changed_file_path)
    )
    forget_status()  # never overwrite an edit because of an old scan
    locally_edited_files = set(get_paths_with_status(15))  # every kind of local change
    # Check every file before changing any of them, so that a clash leaves the folder
    # exactly as it was.
    for file_path in changed_items:
        item_name = os.fsdecode(file_path)
        if item_name in locally_edited_files or (
            file_path not in previous_version and os.path.lexists(item_name)
        ):
            raise FatalError(
                f"Uncommitted '{item_name}' clashes with an incoming change; nothing was changed."
            )
    write_log_message(
        "DEBUG",
        f"Updating {len(changed_items)} file(s) in your folder to match the incoming commits",
    )
    git_index = git_repository.open_index()
    for file_path in changed_items:  # deletions first, so a folder can replace a file
        if file_path not in updated_version:
            item_name = os.fsdecode(file_path)
            remove_file(item_name)
            del git_index[file_path]
            if os.path.dirname(item_name):
                try:
                    os.removedirs(os.path.dirname(item_name))
                except OSError:
                    pass  # the folder is not empty
    for file_path in changed_items:
        if file_path in updated_version:
            file_mode, object_id = updated_version[file_path]
            item_name = os.fsdecode(file_path)
            os.makedirs(os.path.dirname(item_name) or ".", exist_ok=True)
            remove_file(item_name)
            result_status = build_file_from_blob(
                git_repository[object_id], file_mode, os.fsencode(item_name)
            )
            git_index[file_path] = index_entry_from_stat(
                result_status, object_id, mode=file_mode
            )
    git_index.write()
    forget_status()


# Replays unpushed local commits, oldest first, on top of new remote commits. Local
# merge commits are not supported.
# What it does and why: Re-applies your local commits on top of newer remote ones.
# Files used or changed: changes .git and possibly working files.
#
# IN DETAIL:
# Moves your unpushed commits on top of the newest remote commits, which is what git
# pull with rebase does.
# Files and resources involved: writes .git and may change your files.
@with_git_lock
def rebase_onto_upstream():  # replay local commits on the remote ones
    git_repository = runtime_state.repository
    upstream_branch = get_upstream_branch()
    local_id, upstream_id = (
        git_repository.head(),
        git_repository.refs[upstream_branch.tracking],
    )
    write_log_message(
        "DEBUG",
        "Comparing with the remote: are there commits there that are missing here?",
    )
    if count_commits(upstream_id, local_id) == 0:  # nothing new remotely
        write_log_message("DEBUG", "No new remote commits, so no rebase is needed")
        return
    commit_walker = git_repository.get_walker(
        include=[local_id], exclude=[upstream_id], order="topo", reverse=True
    )
    newest_commit = upstream_id
    for list_entry in commit_walker:  # oldest first
        if len(list_entry.commit.parents) != 1:
            raise FatalError(
                "A local merge commit cannot be rebased; a person must resolve it."
            )
        write_log_message(
            "DEBUG",
            f"Re-applying local commit {list_entry.commit.get_id(git_repository.object_format).decode()[:7]} on top of {newest_commit.decode()[:7]}",
        )
        newest_commit = replay_commit(
            list_entry.commit.get_id(git_repository.object_format), newest_commit
        )
    update_working_files(local_id, newest_commit)
    if not git_repository.refs.set_if_equals(b"HEAD", local_id, newest_commit):
        raise FatalError("HEAD changed during the rebase; check git status.")
    forget_status()
    write_log_message(
        "INFO",
        f"Moved local commits on top of the new ones from {upstream_branch.name}; latest commit is now {newest_commit.decode()[:7]}",
    )


# ---------------- Internet check ----------------

PING_HOSTS = ("1.1.1.1", "8.8.8.8")


# Sends one ICMP echo request without the external ping program. If that gives no reply
# (not permitted, or ICMP is filtered), a TCP connection to port 53 is tried.
# What it does and why: Contacts one well-known address to test the connection.
# Files used or changed: none.
#
# IN DETAIL:
# Tests whether one well-known internet server answers.
# Files and resources involved: network.
def ping_host(server_host):
    try:
        with socket.socket(
            socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_ICMP
        ) as ping_socket:
            ping_socket.settimeout(5)
            ping_socket.connect((server_host, 0))
            # type 8 = echo request; the kernel fills in the id and checksum
            ping_socket.send(b"\x08\x00\x00\x00\x00\x00\x00\x01ping")
            if ping_socket.recv(1024)[:1] == b"\x00":  # 0 = echo reply
                return True
    except OSError:
        pass
    try:
        with socket.create_connection((server_host, 53), timeout=5):
            return True
    except OSError:
        return False


# Online means at least one of the two hosts answers.
# What it does and why: Tests the internet connection; compression continues even
#   without it.
# Files used or changed: none.
#
# IN DETAIL:
# Decides whether the internet is available and wakes the upload thread when it is.
# Files and resources involved: network.
def check_internet():
    ping_answers = []
    for server_host in PING_HOSTS:
        ping_answers.append(ping_host(server_host))
        write_log_message(
            "DEBUG",
            f"Ping {server_host}: {'answered' if ping_answers[-1] else 'no answer'}",
        )
    internet_is_working = any(ping_answers)
    changed_items = internet_is_working != runtime_state.online
    runtime_state.online = internet_is_working
    write_log_message(
        ("INFO" if internet_is_working else "WARN") if changed_items else "DEBUG",
        (
            "The internet is working, so I can push your commits to the remote."
            if internet_is_working
            else "There is no internet. I will keep compressing and committing, and push when the connection comes back."
        ),
    )
    if internet_is_working:
        wake_pusher.set()


# What it does and why: Repeats the internet check in the background.
# Files used or changed: none.
#
# IN DETAIL:
# Repeats the internet check in the background.
# Files and resources involved: network.
def watch_internet():  # background thread
    while not shutdown_requested.wait(script_settings.PING_INTERVAL_SECONDS):
        check_internet()


# ---------------- Background push ----------------


# Returns the oldest commit that is not on the remote, with the files it changes, or
# None when everything is pushed.
# What it does and why: Finds the next commit that still has to be uploaded.
# Files used or changed: reads .git.
#
# IN DETAIL:
# Finds the next commit to upload and the files it changes.
# Files and resources involved: reads .git.
@with_git_lock
def get_oldest_unpushed_commit():
    git_repository = runtime_state.repository
    commit_walker = git_repository.get_walker(
        include=[git_repository.head()],
        exclude=[git_repository.refs[get_upstream_branch().tracking]],
        order="topo",
        reverse=True,
    )
    list_entry = next(iter(commit_walker), None)
    if list_entry is None:
        return None
    commit_id = list_entry.commit.get_id(git_repository.object_format)
    previous_version = get_tree_files(list_entry.commit.parents[0])
    updated_version = get_tree_files(commit_id)
    return commit_id, [
        changed_file_path
        for changed_file_path in previous_version.keys() | updated_version.keys()
        if previous_version.get(changed_file_path)
        != updated_version.get(changed_file_path)
    ]


# Fetches, rebases if needed and pushes only the oldest unpushed commit. Returns False
# if a network job fails.
# What it does and why: Downloads remote changes, then uploads the oldest waiting
#   commit.
# Files used or changed: changes .git; may update working files with incoming
#   changes.
#
# IN DETAIL:
# Uploads one commit: test the login, download new commits, move your commits on top of
# them, then push.
# Files and resources involved: network, writes .git.
def push_oldest_commit():
    repository_root = runtime_state.repository.path
    upstream_branch = get_upstream_branch()
    time_limit_seconds = script_settings.GIT_NETWORK_TIMEOUT_SECONDS
    if not getattr(thread_local, "remote_tested", False):
        write_log_message("INFO", "UPLOAD: connecting to the remote to test the login")
        result_status, current_value = run_in_worker_process(
            "list remote",
            time_limit_seconds,
            list_remote,
            repository_root,
            upstream_branch.url,
            get_ssh_settings(),
        )
        if result_status != "ok":
            return False
        if current_value == "mismatch":
            raise FatalError(
                "The local and remote repositories use different hash formats "
                "(SHA-1 and SHA-256). Use a remote with the same format."
            )
        thread_local.remote_tested = True
    write_log_message("INFO", "UPLOAD: checking the remote for new commits")
    # Download first, so that our commit can be placed after anything new on the remote.
    result_status, _ = run_in_worker_process(
        "fetch",
        time_limit_seconds,
        fetch_remote,
        repository_root,
        upstream_branch.url,
        get_ssh_settings(),
        upstream_branch.merge,
        upstream_branch.tracking,
    )
    if result_status != "ok":
        return False
    # Move local commits on top of the downloaded ones, then choose the oldest one that
    # is not yet on the remote.
    rebase_onto_upstream()
    oldest_commit = get_oldest_unpushed_commit()
    if oldest_commit is None:
        return True
    commit_id, changed_items = oldest_commit
    file_signatures = [
        get_file_signature(os.fsdecode(file_path)) for file_path in changed_items
    ]
    size_in_bytes = sum(
        file_signature[1] for file_signature in file_signatures if file_signature
    )
    short_name = commit_id.decode()[:7]
    write_log_message(
        "INFO",
        f"I am starting to push commit {short_name} to the remote. It has {len(changed_items)} file(s), {format_bytes(size_in_bytes)} in total. Please wait until I say the push is complete.",
    )
    started_at = get_current_time()
    result_status, _ = run_in_worker_process(
        "push",
        time_limit_seconds,
        push_remote,
        repository_root,
        upstream_branch.push_url or upstream_branch.url,
        get_ssh_settings(),
        upstream_branch.merge,
        upstream_branch.tracking,
        commit_id,
    )
    if result_status != "ok":
        return False
    with git_lock:
        runtime_state.pushes += 1
        runtime_state.files_pushed += len(changed_items)
        runtime_state.bytes_pushed += size_in_bytes
    write_log_message(
        "SUCCESS",
        f"The push worked: commit {short_name} is now on the remote. It took {format_duration(get_current_time() - started_at)}.",
    )
    return True


# Background thread: while online, pushes queued commits, oldest first. After a failure
# it waits longer each time; compression is not affected.
# What it does and why: Uploads commits while compression carries on, waiting longer
#   after each failure.
# Files used or changed: as for push_oldest_commit.
#
# IN DETAIL:
# The upload thread. It pushes one commit at a time and waits longer after each failure,
# while compression continues.
# Files and resources involved: network, writes .git.
def push_in_background():
    retry_delay, failure_count = get_first_retry_delay(), 0
    # Keep uploading until the script stops. Wait when there is no internet or nothing
    # to upload.
    while not shutdown_requested.is_set():
        wake_pusher.clear()
        if not runtime_state.online or get_oldest_unpushed_commit() is None:
            write_log_message(
                "DEBUG",
                "Push thread is waiting: "
                + ("nothing to push" if runtime_state.online else "no internet"),
            )
            wake_pusher.wait(script_settings.CHECK_INTERVAL_SECONDS)
            continue
        if push_oldest_commit():
            retry_delay, failure_count = get_first_retry_delay(), 0
            continue
        failure_count += 1
        write_log_message(
            "WARN",
            f"Push attempt {failure_count} did not work, so this commit is NOT on the remote yet. It is safe on this computer and I will try again.",
        )
        if 0 < script_settings.NETWORK_MAX_ATTEMPTS <= failure_count:
            raise FatalError(f"Pull/push still failing after {failure_count} attempts.")
        wait_before_retry(retry_delay)
        retry_delay = get_next_retry_delay(retry_delay)


# ---------------- Parallel compression ----------------

active_pdf_jobs = {}  # path -> thread of every PDF being processed
queued_pdf_paths = collections.deque()  # ready PDFs not started yet
solo_paths = set()  # PDFs that must be processed alone, with all the memory
background_threads = []
job_numbers = itertools.count(1)  # never reuse a worker name


# Runs a background thread body and hands any problem to the main thread.
# What it does and why: Passes a background thread's failure to the main thread.
# Files used or changed: none.
#
# IN DETAIL:
# Runs a background job and reports any unexpected failure to the main loop.
# Files and resources involved: none.
def run_guarded(target_function, *positional_arguments):
    try:
        target_function(*positional_arguments)
    except StopSignal:
        pass  # shutting down
    except BaseException as caught_error:
        write_log_message(
            "WARN", f"Background thread failed:\n{traceback.format_exc()}"
        )
        runtime_state.thread_error = caught_error
    finally:
        wake_scheduler.set()


# What it does and why: Starts work that runs alongside the main loop.
# Files used or changed: none.
#
# IN DETAIL:
# Starts a named background thread.
# Files and resources involved: none.
def start_thread(item_name, target_function, *positional_arguments):
    job_thread = threading.Thread(
        target=run_guarded,
        args=(target_function, *positional_arguments),
        name=item_name,
        daemon=True,
    )
    write_log_message("DEBUG", f"Starting background thread '{item_name}'")
    job_thread.start()
    return job_thread


# One PDF job. A memory failure among parallel jobs queues the PDF to run alone.
# What it does and why: Runs one PDF job and schedules a solo retry if it ran out of
#   memory.
# Files used or changed: as for process_pdf_in_folder.
#
# IN DETAIL:
# The work of one compression thread. A PDF that ran out of memory is queued to be tried
# again on its own.
# Files and resources involved: the PDF being processed.
def process_pdf(file_path, runs_alone):
    thread_local.solo = runs_alone
    thread_local.memory_failed_mb = None
    started_at = time.monotonic()
    try:
        compress_and_stage_pdf(file_path, f"[{threading.current_thread().name}]")
    except FileNotFoundError:
        if os.path.lexists(file_path):
            raise  # something else is missing
        write_log_message(
            "WARN", f"'{file_path}' was removed or renamed while being processed"
        )
        return
    finally:
        current_steps.pop(threading.current_thread().name, None)
    with git_lock:
        runtime_state.finished += 1
    write_log_message(
        "INFO",
        f"FINISHED with '{file_path}' after {int(time.monotonic() - started_at)}s "
        f"({runtime_state.finished} done, {len(queued_pdf_paths)} waiting in the queue)",
    )
    has_failed = thread_local.memory_failed_mb is not None
    if has_failed and file_path in runtime_state.skipped_pdfs and not runs_alone:
        if (
            script_settings.PDF_WORKERS > 1
            and script_settings.PDF_MEMORY_LIMIT_MB == "auto"
        ):
            write_log_message("INFO", f"'{file_path}' will be tried again on its own")
            del runtime_state.skipped_pdfs[file_path]
            solo_paths.add(file_path)
            return
    solo_paths.discard(file_path)
    update_memory_list(file_path)


# Starts PDF jobs while there is a free worker and room in the batch. Never waits.
# What it does and why: Gives ready PDFs to free workers while the batch has room.
# Files used or changed: the queued PDFs.
#
# IN DETAIL:
# Removes finished jobs and starts new ones while there is a free worker and room in the
# batch.
# Files and resources involved: reads the repository.
def start_pdf_jobs():
    for file_path, job_thread in list(active_pdf_jobs.items()):
        if not job_thread.is_alive():
            del active_pdf_jobs[file_path]
    if any(
        job_thread.name.startswith("solo") for job_thread in active_pdf_jobs.values()
    ):
        return
    free_slots = (
        script_settings.MAX_BATCH_SIZE - count_staged_files() - len(active_pdf_jobs)
    )
    if free_slots <= 0 or count_staged_bytes() >= script_settings.MAX_BATCH_BYTES:
        return
    if not queued_pdf_paths:
        queued_pdf_paths.extend(
            list_pdfs_to_compress(free_slots, excluded_items=set(active_pdf_jobs))
        )
        if queued_pdf_paths:
            write_log_message("INFO", f"{len(queued_pdf_paths)} PDF(s) are ready")
    # Start jobs until every worker is busy, the batch is full or the queue is empty. A
    # PDF that needs all the memory runs only when nothing else is running.
    while (
        queued_pdf_paths
        and free_slots > 0
        and len(active_pdf_jobs) < script_settings.PDF_WORKERS
    ):
        file_path = queued_pdf_paths[0]
        runs_alone = file_path in solo_paths
        if runs_alone and active_pdf_jobs:
            return  # let the running jobs finish first
        queued_pdf_paths.popleft()
        if not os.path.isfile(file_path) or not is_pdf_finished_downloading(file_path):
            continue
        verify_free_disk_space()
        item_name = f"{'solo' if runs_alone else 'pdf'}-{next(job_numbers)}"
        active_pdf_jobs[file_path] = start_thread(
            item_name, process_pdf, file_path, runs_alone
        )
        free_slots -= 1
        if runs_alone:
            return


# Ends helper processes and threads, and makes sure none is writing the Git index.
# What it does and why: Ends helper processes and threads before the script exits.
# Files used or changed: none directly.
#
# IN DETAIL:
# Tells all threads and helper processes to stop when the script ends.
# Files and resources involved: none.
def stop_background_work():
    shutdown_requested.set()
    wake_pusher.set()
    for running_process in multiprocessing.active_children():
        running_process.terminate()
    for job_thread in [*active_pdf_jobs.values(), *background_threads]:
        job_thread.join(10)


# ---------------- Main ----------------


# Performs all startup checks in order, pushes commits left over from an earlier run and
# then loops until stopped: PDFs, other files, push limits, heartbeat, sleep.
# What it does and why: Performs startup checks, then repeatedly compresses, stages
#   and commits until stopped.
# Files used or changed: the whole repository.
#
# IN DETAIL:
# Performs the startup checks and then repeats the main loop: start PDF jobs, stage
# other files, commit when a limit is reached and report status.
# Files and resources involved: everything the script uses.
def run_synchronization():  # startup and main loop
    apply_options()  # load settings
    if script_settings.LOG_LEVEL_NUMBER == 1:
        start_detailed_logging()
    elif script_settings.LOG_LEVEL_NUMBER == 2:
        sys.addaudithook(log_system_event)  # file actions only
    write_log_message(
        "INFO",
        "Auto git sync starting. Line format: date time [LEVEL] [process id] function: message. DEBUG=step detail, INFO=normal events, WARN=a problem, FATAL=the script stops, SUCCESS=push done",
    )  # first message
    write_log_message(
        "INFO",
        "HOW TO READ THIS LOG: INFO is normal activity, SUCCESS means work reached "
        "the remote, WARN is a problem to look at and FATAL means the script stopped. "
        "The order of work is: find changed files, check and compress PDFs, stage "
        "them, commit a batch on this computer, then push it. A commit is only safe "
        "on the remote after a SUCCESS line says so.",
    )
    acquire_single_instance_lock()  # one copy only
    write_log_message("INFO", "STARTUP: Opening the Git repository")
    enter_repository_root()  # open the repository
    ensure_identity()  # fail or ask now, not at the first commit
    write_log_message("INFO", "STARTUP: Preparing the temporary folder")
    prepare_temporary_directory()  # also removes old leftovers
    write_log_message("INFO", "STARTUP: Checking the remote settings")
    verify_remote_access()  # test the login
    start_following_extra_logs()  # other logs
    log_all_options()  # show settings
    write_log_message(
        "INFO",
        "STARTUP: Looking for new and changed files (can take a while in a large repository)",
    )
    log_environment_report()  # show details
    verify_free_disk_space()  # disk check
    log_memory_list()  # PDFs an earlier run could not handle
    if script_settings.CHECK_BLANK_PAGES_AT_START:
        write_log_message("INFO", "Checking new and changed PDFs for empty pages")
        scan_for_blank_pages(os.getcwd())
    write_log_message("INFO", "STARTUP: Checking the internet connection")
    check_internet()
    write_log_message(
        "INFO",
        f"Startup checks passed; {script_settings.PDF_WORKERS} compression worker(s) (stop with Ctrl+C)",
    )
    runtime_state.started = runtime_state.last_push = runtime_state.last_heartbeat = (
        get_current_time()
    )  # start timers; last_push is when the last batch was committed
    # Two helpers run alongside the main loop: one watches the internet connection and
    # one uploads commits. A slow upload therefore never stops compression.
    background_threads.append(start_thread("ping", watch_internet))
    background_threads.append(start_thread("push", push_in_background))
    # THE MAIN LOOP. Everything before this line happens once. Everything inside repeats
    # until you stop the script. Each pass starts new work, collects finished work and
    # reports what is going on, then sleeps until a job finishes or the check interval
    # passes.
    while True:  # until stopped
        wake_scheduler.clear()
        if runtime_state.thread_error:
            raise FatalError(
                f"A background thread failed: {runtime_state.thread_error}"
            )
        runtime_state.cycle += 1  # count the pass
        forget_status()  # one fresh scan per pass
        start_pdf_jobs()  # step 1: PDFs, several at once
        stage_other_changed_files()  # step 2: other files
        batch_figures = get_batch_figures()  # step 3: figures
        if is_batch_ready(*batch_figures):  # step 4: limit reached
            commit_batch()  # commit now; the push thread uploads it
        log_heartbeat_if_due(*batch_figures)  # status line
        log_overview(*batch_figures)
        log_progress()  # what the workers are doing
        log_completion_status()  # anything left to do?
        wake_scheduler.wait(script_settings.CHECK_INTERVAL_SECONDS)


# Logs what every part of the script is doing right now.
# What it does and why: Shows what each worker, the queue and the upload are doing.
# Files used or changed: reads .git.
#
# IN DETAIL:
# A detailed snapshot of workers, queue, batch and unpushed commits.
# Files and resources involved: reads .git.
@with_git_lock
def log_overview(files_involved, size_in_bytes, age_seconds):
    tracking_reference = runtime_state.repository.refs[get_upstream_branch().tracking]
    write_log_message(
        "DEBUG",
        f"OVERVIEW cycle {runtime_state.cycle}: internet {'up' if runtime_state.online else 'down'}; "
        f"{len(active_pdf_jobs)} of {script_settings.PDF_WORKERS} workers busy; {len(queued_pdf_paths)} PDF(s) queued; "
        f"batch {files_involved} file(s), {format_bytes(size_in_bytes)}, {age_seconds}s old; "
        f"{count_commits(runtime_state.repository.head(), tracking_reference)} commit(s) not pushed",
    )
    for file_path, job_thread in active_pdf_jobs.items():
        write_log_message(
            "DEBUG", f"OVERVIEW {job_thread.name} is working on '{file_path}'"
        )


# Says when there is nothing left to compress, and whether it has all been uploaded.
# Printed when the situation changes, and repeated every HEARTBEAT_SECONDS.
# What it does and why: Says whether anything is left to compress or upload.
# Files used or changed: reads repository status.
#
# IN DETAIL:
# Says in plain words whether anything is still waiting to be compressed, committed or
# pushed.
# Files and resources involved: reads the repository.
@with_git_lock
def log_completion_status():
    failed_pdfs, to_compress, other_change_count, too_large_count = (
        [],
        set(queued_pdf_paths),
        0,
        0,
    )
    to_compress.update(
        file_path
        for file_path, job_thread in active_pdf_jobs.items()
        if job_thread.is_alive()
    )
    for file_path in get_paths_with_status(WORKTREE_CHANGED | WORKTREE_DELETED):
        file_signature = get_file_signature(file_path)
        if is_pdf(file_path) and file_signature:
            if runtime_state.skipped_pdfs.get(file_path) == file_signature:
                failed_pdfs.append(file_path)
            else:
                to_compress.add(file_path)
        elif (
            file_signature and file_signature[1] > script_settings.GITHUB_MAX_FILE_BYTES
        ):
            too_large_count += 1
        else:
            other_change_count += 1
    git_repository = runtime_state.repository
    tracking_reference = git_repository.refs[get_upstream_branch().tracking]
    staged_count = count_staged_files()
    unpushed_count = count_commits(git_repository.head(), tracking_reference)
    too_large_count = max(too_large_count, runtime_state.oversized)
    log_level_name = "INFO"

    if to_compress:
        log_text = (
            f"WE STILL NEED TO COMPRESS: {len(to_compress)} PDF(s) are not finished yet. "
            "Some may still be downloading."
        )
        if staged_count or unpushed_count:
            log_text += (
                f" Also, not everything is pushed: {staged_count} file(s) are waiting to be "
                f"committed and {unpushed_count} commit(s) are waiting to be pushed."
            )
    elif staged_count or unpushed_count or other_change_count:
        log_text = (
            "COMPRESSED BUT NOT PUSHED: no PDFs are left to compress, but not "
            f"everything is on the remote yet. {other_change_count} change(s) still need staging, "
            f"{staged_count} file(s) are waiting to be committed, and {unpushed_count} commit(s) "
            "are waiting to be pushed."
        )
        if not runtime_state.online:
            log_text += " There is no internet, so I will push when it comes back."
    elif failed_pdfs or too_large_count:
        log_level_name = "WARN"
        log_text = (
            "NOT EVERYTHING IS PUSHED: nothing else is waiting, but some files could "
            "not be uploaded (details below)."
        )
    else:
        log_level_name = "SUCCESS"
        log_text = (
            "ALL PUSHED: there is nothing left to compress, commit or push. "
            "I am now waiting for new or changed files."
        )
    if failed_pdfs:
        log_level_name = "WARN"
        log_text += (
            f" {len(failed_pdfs)} PDF(s) could not be processed and are NOT uploaded, "
            f"for example: {sorted(failed_pdfs)[:5]}."
        )
    if too_large_count:
        log_level_name = "WARN"
        log_text += f" {too_large_count} file(s) are too large to upload."

    current_time_seconds = get_current_time()
    if (
        log_text == runtime_state.status_message
        and current_time_seconds - runtime_state.status_logged
        < script_settings.HEARTBEAT_SECONDS
    ):
        return
    runtime_state.status_message, runtime_state.status_logged = (
        log_text,
        current_time_seconds,
    )
    write_log_message(log_level_name, log_text)


# Commits the staged batch on this computer and wakes the push thread.
# What it does and why: Commits the staged batch and wakes the upload thread.
# Files used or changed: changes .git.
#
# IN DETAIL:
# Commits the staged batch, wakes the upload thread and restarts the batch timer.
# Files and resources involved: writes .git.
@with_git_lock
def commit_batch():
    if count_staged_files():
        commit_staged_batch()
        wake_pusher.set()
    runtime_state.last_push = get_current_time()  # restart the batch timer


# Logs the exit code and final totals and removes the temporary folder, however the
# script ends.
# What it does and why: Stops background work and removes scratch files when the
#   script ends.
# Files used or changed: deletes .git/auto-sync-tmp.
#
# IN DETAIL:
# Runs however the script ends: stops background work, prints final totals and removes
# scratch files.
# Files and resources involved: deletes .git/auto-sync-tmp.
def clean_up(exit_code):  # runs however the script ends
    if not runtime_state.work_directory:  # nothing was started
        return  # done
    write_log_message(
        "INFO",
        f"Shutting down with exit code {exit_code} (0 or 130 = normal stop, anything else = error). Temporary files are removed",
    )  # report
    stop_background_work()
    if runtime_state.started:  # the loop ran
        log_statistics()  # final totals
    shutil.rmtree(runtime_state.work_directory, ignore_errors=True)  # delete it


# Signal handler for Ctrl+C and termination.
# In more detail: Ctrl+C or a stop request is turned into an exception, so clean-up
#   still happens.
#
# IN DETAIL:
# Turns Ctrl+C or a stop request into an orderly shutdown.
# Files and resources involved: none.
def raise_stop_signal(signal_number, stack_frame):  # signal handler
    raise StopSignal()  # leave the main loop


# Rejects command line arguments, installs the signal handlers, runs the script and
# turns each kind of ending into an exit code.
# What it does and why: Starts the script and turns each kind of ending into an exit
#   code.
# Files used or changed: none directly.
#
# IN DETAIL:
# The starting point of the program. It runs the script and turns each way of ending
# into an exit code.
# Files and resources involved: none.
def run_script_and_return_exit_code():  # entry point
    if len(sys.argv) > 1:  # arguments given
        print(
            f"upload.py: this script takes no arguments (got: {' '.join(sys.argv[1:])}).",
            file=sys.stderr,
        )  # explain
        return 2  # wrong usage
    for output_stream in (sys.stdout, sys.stderr):  # both outputs
        output_stream.reconfigure(errors="backslashreplace")  # odd names must not crash
    signal.signal(signal.SIGINT, raise_stop_signal)  # Ctrl+C
    signal.signal(signal.SIGTERM, raise_stop_signal)  # service stop
    exit_code = 1  # assume failure
    try:  # catch every ending
        run_synchronization()  # do the work
    except StopSignal:  # asked to stop
        write_log_message("WARN", "Stop requested (Ctrl+C or service stop)")  # report
        exit_code = 130  # usual code
    except FatalError as caught_error:  # known serious problem
        write_log_message("FATAL", f"{caught_error} Exiting immediately.")  # report
    except SystemExit as caught_error:  # option error
        exit_code = caught_error.code  # keep its code
    except Exception:  # anything unexpected
        write_log_message(
            "FATAL", f"Unexpected error:\n{traceback.format_exc()}"
        )  # details
    finally:  # always
        clean_up(exit_code)  # tidy up
    return exit_code  # result


if __name__ == "__main__":  # run directly, not as a worker
    sys.exit(run_script_and_return_exit_code())  # start
