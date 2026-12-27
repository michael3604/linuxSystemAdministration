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
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from datetime import date, datetime, timezone

# the messages library is shared by all scripts of the repository: ../lib, seen from the folder of this script
sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "lib"))
from messages import inf, vrb, wrn, err, set_verbose  # noqa: E402


# Function to set up and handle command-line arguments using argparse
def parse_arguments():
    class CustomFormatter(argparse.ArgumentDefaultsHelpFormatter, argparse.RawTextHelpFormatter):
        def _get_help_string(self, action):  # show only defaults that carry information, no "(default: False)"
            return action.help if action.default in (None, False) else super()._get_help_string(action)

    parser = argparse.ArgumentParser(formatter_class=CustomFormatter)
    parser.description = "Keeps an index of the keywords and dates of all pictures and videos in a folder, for memoriesDrawer.py."
    parser.epilog = f'''
technical documentation:
    needs exiftool (libimage-exiftool-perl). The folder is only read.
    workflow
      1) get the youngest change in the folder and the number of pictures and videos
      2) stop if there was no change since the start of the last scan (minus {MARGIN_SECONDS // 60} minutes) and the number is the same
      3) otherwise read the metadata of all files and replace the index
      4) report the difference as a warning (= push message). No push message if nothing was added, removed or changed
    youngest change
      Uses the ctime of files (including .xmp) and folders. The mtime is not reliable, because programs can set it, e.g.
      Lightroom plug-ins to the capture date. The ctime of a folder changes if something in it is renamed, moved or deleted.
    safety
      - If the folder has no files, or less than half as many as the index, it is probably not mounted: error, the old index is kept.
      - The index is replaced in one step, so that memoriesDrawer.py never reads half a file.
    content of the index
      {{"scanStart": "2026-12-28T03:30:00+00:00", "amount": 2678,
       "files": [{{"path": "/mnt/memories/Lightroom/2024/08/02/a.jpg", "type": "image", "taken": "2024-08-02T19:30:14",
                  "tags": ["people|Paul", "technical|Memories"]}}]}}
      - tags: Lightroom keywords with their hierarchy (XMP field HierarchicalSubject), for videos from clip.mp4.xmp.
        They are missing if "Write Keywords as Lightroom Hierarchy" was off when publishing.
      - taken: from the metadata, otherwise from the folder yyyy/mm/dd. Files without any date are not in the index.
    exit code: 0, or 1 after an error
example for /etc/crontab (avoid the time of dailyMain.bsh, because it stops the containers):
    30 3 * * * root /scripts/memories/memoriesIndexer.py
'''
    parser.add_argument('--folder', default='/mnt/memories', help='folder with the files, including all folders below it')
    parser.add_argument('--index', default='/var/lib/memories/index.json', help='index file')
    parser.add_argument('--forceRescan', action='store_true', help='always scan, and accept that many files are gone')
    parser.add_argument('-v', '--verbose', action='store_true', help='enable verbose output')
    return parser.parse_args()


IMAGES = (".jpg", ".jpeg", ".png")
VIDEOS = (".mp4", ".mov", ".m4v")
MARGIN_SECONDS = 300  # files changed shortly before the last scan are treated as new, to be on the safe side


def list_folder(folder):
    '''returns two dictionaries, without opening any file:
    changes = {path: ctime} of all folders, pictures, videos and .xmp files
    media   = {path of a picture or video: path of the file that contains its metadata}'''
    def stop(error):  # os.walk would silently skip unreadable folders
        raise error

    changes, media = {}, {}
    for directory, _, names in os.walk(folder, onerror=stop):  # visits the folder and all folders below it
        changes[directory] = os.stat(directory).st_ctime
        present = set(names)
        for name in names:
            is_media = name.lower().endswith(IMAGES + VIDEOS)
            # names with a leading dot are helper files, e.g. of macOS or of an upload that is still running
            if name.startswith(".") or not (is_media or name.lower().endswith(".xmp")):
                continue
            path = os.path.join(directory, name)
            try:
                changes[path] = os.stat(path).st_ctime
            except FileNotFoundError:  # deleted since os.walk has read the folder
                continue
            if is_media:
                has_xmp = name.lower().endswith(VIDEOS) and f"{name}.xmp" in present  # clip.mp4 -> clip.mp4.xmp
                media[path] = f"{path}.xmp" if has_xmp else path
    return changes, media


def read_index(path):
    '''content of the index, or None if there is none'''
    try:
        with open(path, encoding="utf-8") as file:
            index = json.load(file)
        index["scanStart"] = datetime.fromisoformat(index["scanStart"]).timestamp()  # seconds since 1970, like the ctime
        index["paths"] = {entry["path"] for entry in index["files"]}
        index["amount"] += 0  # fails if it is missing or no number
        return index
    except FileNotFoundError:
        inf("no index yet:", path)
    except (ValueError, KeyError, TypeError) as e:  # the index can always be rebuilt
        wrn(f"index is damaged and will be rebuilt: {path} ({type(e).__name__}: {e})")
    return None


def read_taken(entry, path):
    '''date and time from the metadata, otherwise the date of the folder, otherwise None'''
    taken = str(entry.get("DateTimeOriginal", ""))[:19]
    match = re.search(r"/(\d{4})/(\d{2})/(\d{2})/[^/]*$", path)  # .../2024/08/02/a.jpg
    for candidate in (taken, "-".join(match.groups()) + "T00:00:00" if match else ""):
        try:
            date.fromisoformat(candidate[:10])  # raises ValueError for e.g. 0000-00-00
            return candidate
        except ValueError:
            pass  # try the next candidate
    return None


def read_metadata(media):
    '''the entries for the index'''
    sources = {source: path for path, source in media.items()}  # the other way round: metadata file -> picture or video
    command = ["exiftool", "-json", "-fast2", "-charset", "filename=utf8", "-d", "%Y-%m-%dT%H:%M:%S",
               "-DateTimeOriginal", "-XMP-lr:HierarchicalSubject", "-@", "-"]
    # "-@ -" makes exiftool read the file names from standard input, one per line. No limit for their number
    result = subprocess.run(command, input="\n".join(sources), capture_output=True, encoding="utf-8")
    try:
        entries = json.loads(result.stdout)
    except ValueError:
        raise RuntimeError(f"exiftool failed: {result.stderr.strip()[:500]}") from None

    files = []
    without_tags = 0
    for entry in entries:
        path = sources[entry["SourceFile"]]
        taken = read_taken(entry, path)
        if not taken:
            vrb("no date:", path)
            continue
        tags = entry.get("HierarchicalSubject", [])
        if not isinstance(tags, list):  # exiftool returns a single keyword without a list
            tags = [tags]
        without_tags += not tags  # True counts as 1
        files.append({
            "path": path,
            "type": "video" if path.lower().endswith(VIDEOS) else "image",
            "taken": taken,
            "tags": [str(tag) for tag in tags],  # a keyword like 2019 arrives as a number
        })
    files.sort(key=lambda file: file["path"])
    inf(f"{len(files)} files read, {without_tags} of them without nested keywords; {len(media) - len(files)} files without date or unreadable")
    return files


def write_index(path, content):
    temporary = f"{path}.tmp"
    with open(temporary, "w", encoding="utf-8") as file:
        json.dump(content, file, ensure_ascii=False)
    os.replace(temporary, path)  # rename, replaces the old index in one step


def report(old, files, media, changes):
    paths = {file["path"] for file in files}
    if not old:
        inf(f"index created: {len(paths)} files")
        return
    limit = old["scanStart"] - MARGIN_SECONDS
    added = len(paths - old["paths"])  # difference of two sets: only in the new index
    removed = len(old["paths"] - paths)
    # in both, and the file itself or its .xmp file was written since the last scan
    changed = sum(max(changes[path], changes[media[path]]) > limit for path in paths & old["paths"])
    text = f"media memories updated: {added} files added, {removed} files removed, {changed} files changed, new file count: {len(paths)} files"
    (wrn if added or removed or changed else inf)(text)


def main():
    scan_start = time.time()  # before listing the folder, so that a file arriving during the scan is noticed the next time
    changes, media = list_folder(args.folder)
    youngest = max(changes, key=changes.get)  # the path with the latest ctime
    if changes[youngest] > scan_start + 60:
        wrn("changed in the future, this causes a scan every day:", youngest)
    old = read_index(args.index)

    if not args.forceRescan:
        if old and changes[youngest] <= old["scanStart"] - MARGIN_SECONDS and len(media) == old["amount"]:
            inf(f"no changes detected, {len(media)} files")
            return
        if not media or old and len(media) < old["amount"] / 2:
            raise RuntimeError(f"{args.folder}: only {len(media)} files, {old['amount'] if old else 'no'} files in the index. "
                               "Is it mounted? If this is correct: --forceRescan")
    vrb("youngest change:", youngest)

    files = read_metadata(media)
    start = datetime.fromtimestamp(scan_start, timezone.utc).isoformat(timespec="seconds")
    write_index(args.index, {"scanStart": start, "amount": len(media), "files": files})
    report(old, files, media, changes)


if __name__ == "__main__":
    args = parse_arguments()  # Parse arguments
    set_verbose(args.verbose)
    try:
        os.makedirs(os.path.dirname(os.path.abspath(args.index)), exist_ok=True)
        with open(f"{args.index}.lock", "w") as lock:  # the lock ends with the script, even if it crashes
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises BlockingIOError if another indexer is running
            main()
    except BlockingIOError:
        err("another indexer is already running")
    except (OSError, RuntimeError, ValueError) as e:  # expected problems: one clear line and a push message
        err(f"{type(e).__name__}: {e}")
