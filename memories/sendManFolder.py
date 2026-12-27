#!/usr/bin/env python3
'''
Licence:
Copyright 2026 Michael Neumeier
Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated documentation files (the "Software"),
to deal in the Software without restriction, including without limitation the rights to use, copy, modify, merge, publish, distribute, sublicense,
and/or sell copies of the Software, and to permit persons to whom the Software is furnished to do so, subject to the following conditions:
The above copyright notice and this permission notice shall be included in all copies or substantial portions of the Software.
THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
DEALINGS IN THE SOFTWARE.

For technical documentation please see function "parse_arguments" a bit further down.
'''

import argparse
import configparser
import fcntl
import os
import sys
from datetime import datetime

# signalSender.py is in the same folder, python always searches there. It also makes ../lib known, so it has to come first
from signalSender import IMAGES, VIDEOS, SendError, ServiceError, add_common_arguments, read_captions, read_group_id, send
from messages import inf, wrn, err, set_verbose


# Function to set up and handle command-line arguments using argparse
def parse_arguments():
    class CustomFormatter(argparse.ArgumentDefaultsHelpFormatter, argparse.RawTextHelpFormatter):
        def _get_help_string(self, action):  # show only defaults that carry information, no "(default: False)"
            return action.help if action.default in (None, False) else super()._get_help_string(action)

    # allow_abbrev=False: a shortened or wrong option is an error
    parser = argparse.ArgumentParser(formatter_class=CustomFormatter, allow_abbrev=False)
    parser.description = "Sends every picture, video and text file of a folder once to a Signal group."
    parser.epilog = f'''
technical documentation:
    messages
      - One message per file, in the order of the file names, including all folders below --folder.
      - Pictures ({" ".join(IMAGES)}) and videos ({" ".join(VIDEOS)}): with their caption, if there is one.
      - {TEXT_EXTENSION}: the content is the message, at most {MAX_TEXT_BYTES} bytes.
      - All other files and everything with a leading dot are ignored, e.g. unfinished files of rsync.
    marker
      After the confirmation, a marker is written to --reports, in the same folder structure:
        media/2026-08-09/beach.jpg  ->  reports/2026-08-09/beach.jpg.sent
      - The marker gets the time stamp (mtime) of the file. If the file is newer than its marker, it was edited and is sent again.
        The ctime is not used, because it also changes with e.g. chown, and then everything would be sent again.
      - The content of the marker does not matter. To send a file again, delete its marker.
      - --reports has to exist, because with a wrong path everything would be sent again.
    errors
      - A file that cannot be sent is tried again on the next run. The other files are sent nevertheless, unless the
        signal-cli service cannot be reached.
      - If the connection fails between sending and confirmation, the file is sent again: rather twice than never.
    exit code: 0 everything is sent, 1 error, 2 wrong options
example for /etc/crontab:
    0 8 * * * root /scripts/memories/sendManFolder.py --folder /mnt/temp/sendman/media --reports /mnt/temp/sendman/reports --to family
'''
    parser.add_argument('--folder', required=True, help='folder with the files')
    parser.add_argument('--reports', required=True, help='folder for the markers')
    parser.add_argument('--to', required=True, metavar='GROUP', help='name of the group in the groups file')
    parser.add_argument('--maxFiles', type=int, default=100,
                        help='send nothing if there are more new files than this,\nbecause the markers are probably missing')
    add_common_arguments(parser)
    return parser.parse_args()


TEXT_EXTENSION = ".txt"
MAX_TEXT_BYTES = 20000
LOCK_FILE = "/run/lock/sendManFolder.lock"


def find_files(folder):
    '''all files that can be sent, sorted by name'''
    def stop(error):  # os.walk would silently skip unreadable folders
        raise error

    files = []
    for directory, folders, names in os.walk(folder, onerror=stop):
        folders[:] = [name for name in folders if not name.startswith(".")]  # [:] changes the list itself, os.walk uses it
        files += [os.path.join(directory, name) for name in names
                  if not name.startswith(".") and name.lower().endswith(IMAGES + VIDEOS + (TEXT_EXTENSION,))]
    return sorted(files)


def marker_path(path):
    '''media/2026-08-09/beach.jpg -> reports/2026-08-09/beach.jpg.sent'''
    return os.path.join(args.reports, os.path.relpath(path, args.folder) + ".sent")


def is_sent(path):
    '''True if there is a marker that is not older than the file'''
    try:
        # 1 second tolerance, because not every file system stores fractions of a second
        return os.path.getmtime(path) <= os.path.getmtime(marker_path(path)) + 1
    except FileNotFoundError:
        return False


def write_marker(path, modified):
    marker = marker_path(path)
    with open(marker, "w", encoding="utf-8") as file:
        file.write(f"sent {datetime.now().astimezone().isoformat(timespec='seconds')}\n")
    # the time stamp of the file, not the current time. So an edit is noticed even if it was made on the laptop before the
    # first version was sent, but was copied to the server later
    os.utime(marker, (modified, modified))


def read_text(path):
    if os.path.getsize(path) > MAX_TEXT_BYTES:
        raise SendError(f"text is longer than {MAX_TEXT_BYTES} bytes")
    try:
        with open(path, encoding="utf-8-sig") as file:  # -sig: ignores the invisible mark that Windows writes at the beginning
            text = file.read().strip()
    except UnicodeDecodeError:
        raise SendError("text is not UTF-8") from None
    if not text:
        raise SendError("text is empty")
    return text


def main():
    if not os.path.isdir(args.reports):
        raise ValueError(f"--reports {args.reports} does not exist. If nothing was sent yet, create it")
    files = [path for path in find_files(args.folder) if not is_sent(path)]
    if not files:
        inf("no new files in", args.folder)
        return
    if len(files) > args.maxFiles:
        text = f"{len(files)} files to send, but --maxFiles is {args.maxFiles}. Are the markers in {args.reports} missing?"
        if not args.dryRun:
            raise ValueError(f"{text} Nothing was sent")
        inf(text)
    inf(f"{len(files)} files to send, reading their captions")  # takes a while with many files
    # with --dryRun, the id does not have to be known yet
    group_id = None if args.dryRun else read_group_id(args.groupsFile, args.to)
    captions = read_captions([path for path in files if not path.lower().endswith(TEXT_EXTENSION)])

    failed = []
    for path in files:
        try:
            if not args.dryRun:
                # check before sending: without a marker, the file would be sent again every day
                reports = os.path.dirname(marker_path(path))
                os.makedirs(reports, exist_ok=True)
                if not os.access(reports, os.W_OK):
                    raise SendError(f"{reports} is not writable")
            modified = os.path.getmtime(path)  # before sending, so that a change during sending is noticed the next time
            if path in captions:
                send(args, group_id, captions[path], [path])
            else:
                send(args, group_id, read_text(path))
            if not args.dryRun:
                write_marker(path, modified)
        except ServiceError:
            raise  # the other files would fail, too
        except (SendError, FileNotFoundError) as e:
            inf(f"not sent: {path}: {e}")
            failed.append(f"{os.path.basename(path)} ({e})")
    if failed:
        wrn(f"{args.to}: {len(failed)} of {len(files)} files not sent: {', '.join(failed[:5])}{', ...' if len(failed) > 5 else ''}")
        sys.exit(1)
    if not args.dryRun:
        inf(f"{args.to}: {len(files)} files sent")


if __name__ == "__main__":
    args = parse_arguments()  # Parse arguments
    set_verbose(args.verbose)
    try:
        with open(LOCK_FILE, "w") as lock:  # the lock ends with the script, even if it crashes
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises BlockingIOError if another one is running
            main()
    except BlockingIOError:
        err("another sendManFolder.py is already running")
    except (OSError, ValueError, SendError, configparser.Error) as e:  # expected problems: one clear line and a push message
        err(f"{type(e).__name__}: {e}")
