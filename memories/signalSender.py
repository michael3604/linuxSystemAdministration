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

library of sendManJson.py and sendManFolder.py: sends messages through the signal-cli service
  - signal-cli runs permanently as a service, because only one program at a time can use a Signal account. This library is
    a client: it writes one line of JSON to the socket of the service and waits for the answer (JSON-RPC, see
    https://github.com/AsamK/signal-cli/blob/master/man/signal-cli-jsonrpc.5.adoc).
  - confirmed: the service has answered without an error, so the Signal server has accepted the message. This does not mean
    that every phone has received it.
  - needs exiftool (libimage-exiftool-perl) and Pillow (python3-pil)
'''

import configparser
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile

# the messages library is shared by all scripts of the repository: ../lib, seen from the folder of this script
sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "lib"))
from messages import inf, vrb  # noqa: E402

IMAGES = (".jpg", ".jpeg", ".png")
VIDEOS = (".mp4", ".mov", ".m4v")
WORK_FOLDER = "/var/lib/sendMan"  # for the copies that are sent. Not /tmp, because services often have a private /tmp
MAX_PIXELS = 2048  # longer side of the reduced pictures
TIMEOUT_SECONDS = 900  # for one message. Uploading videos can take long


class SendError(Exception):
    '''the message was not confirmed'''


class ServiceError(SendError):
    '''the signal-cli service does not work at all, so it makes no sense to try the next message'''


def add_common_arguments(parser):
    '''the options that both senders have'''
    parser.add_argument('--groupsFile', default='/etc/3604/sendMan/groups.conf', help='file with the settings of all groups')
    parser.add_argument('--socket', default='/run/signal-cli/socket', help='socket of the signal-cli service')
    parser.add_argument('--dryRun', action='store_true', help='only show what would be sent. Works without the signal-cli service')
    parser.add_argument('-v', '--verbose', action='store_true', help='enable verbose output')


def read_group_id(path, group):
    config = configparser.ConfigParser(interpolation=None)  # None: a % has no special meaning
    with open(path, encoding="utf-8") as file:
        config.read_file(file)
    if group not in config:
        raise ValueError(f"no group [{group}] in {path}")
    group_id = config[group].get("id", "").strip()
    if not group_id or group_id.startswith("<"):  # < : still the placeholder of the documentation
        raise ValueError(f"group [{group}] has no id in {path}")
    return group_id


def read_captions(paths):
    '''{path: caption}, with an empty text for files without a caption'''
    sources = {}  # {file that contains the metadata: picture or video}
    for path in paths:
        has_xmp = path.lower().endswith(VIDEOS) and os.path.exists(f"{path}.xmp")  # clip.mp4 -> clip.mp4.xmp
        sources[f"{path}.xmp" if has_xmp else path] = path
    captions = dict.fromkeys(paths, "")
    if not sources:
        return captions
    # The EXIF field ImageDescription is not used, because some cameras write a fixed text there.
    # "-@ -" makes exiftool read the file names from standard input, one per line
    command = ["exiftool", "-json", "-charset", "filename=utf8", "-XMP-dc:Description", "-IPTC:Caption-Abstract", "-@", "-"]
    result = subprocess.run(command, input="\n".join(sources), capture_output=True, encoding="utf-8")
    try:
        entries = json.loads(result.stdout)
    except ValueError:
        raise ValueError(f"exiftool failed: {result.stderr.strip()[:500]}") from None
    for entry in entries:
        caption = entry.get("Description") or entry.get("Caption-Abstract") or ""
        captions[sources[entry["SourceFile"]]] = str(caption).strip()  # str(): a caption like 2019 arrives as a number
    return captions


def prepare(source, target):
    '''reduced copy of a picture without metadata, or an unchanged copy of a video'''
    if source.lower().endswith(VIDEOS):
        shutil.copyfile(source, target)
    else:
        from PIL import Image, ImageOps  # imported here, so that --dryRun works without Pillow
        with Image.open(source) as image:
            profile = image.info.get("icc_profile")  # colour profile, otherwise some pictures would look pale
            image = ImageOps.exif_transpose(image)  # turn upright, because the orientation is lost with the metadata
            image.thumbnail((MAX_PIXELS, MAX_PIXELS))  # only makes it smaller, never larger
            image = image.convert("RGB")
            image.info.clear()  # comments and the like, so that they are not written to the copy
            image.save(target, "JPEG", quality=85, icc_profile=profile)
    os.chmod(target, 0o644)  # the signal-cli service runs as another user


def call_service(socket_path, method, params):
    '''sends one request to the signal-cli service and returns the content of "result" of its answer'''
    request = {"jsonrpc": "2.0", "id": "1", "method": method, "params": params}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(TIMEOUT_SECONDS)
        try:
            connection.connect(socket_path)
        except OSError as e:
            raise ServiceError(f"cannot reach the signal-cli service at {socket_path}: {e}") from None
        try:
            connection.sendall(json.dumps(request).encode() + b"\n")
            for line in connection.makefile(encoding="utf-8"):  # the service answers with one line of JSON
                answer = json.loads(line)
                if answer.get("id") != "1":
                    continue  # no answer to this request, e.g. a received message, which every client gets
                if "error" in answer:
                    raise SendError(f"signal-cli: {answer['error'].get('message')}")
                return answer.get("result", {})
        except TimeoutError:
            raise ServiceError(f"no confirmation within {TIMEOUT_SECONDS} seconds") from None
        except (OSError, ValueError) as e:
            raise ServiceError(f"connection to the signal-cli service failed before the confirmation: {e}") from None
    raise ServiceError("the signal-cli service closed the connection before the confirmation")


def send(args, group_id, text, files=()):
    '''sends one message with a text and any number of files, returns only if it was confirmed. args = the common options'''
    description = " | ".join([text.replace("\n", " ")[:80] or "(no text)", *files])
    if args.dryRun:
        inf("dry run, not sent:", description)
        return
    os.makedirs(WORK_FOLDER, exist_ok=True)
    # The copies are deleted at the end of "with", and that is after the confirmation or an error
    with tempfile.TemporaryDirectory(dir=WORK_FOLDER) as folder:
        os.chmod(folder, 0o755)  # default is 0o700, but the service has to read the copies
        copies = []
        for number, source in enumerate(files, start=1):
            extension = os.path.splitext(source)[1].lower() if source.lower().endswith(VIDEOS) else ".jpg"
            copy = os.path.join(folder, f"{number}{extension}")  # neutral names, the original name is not sent
            try:
                prepare(source, copy)
            except Exception as e:  # a damaged picture can cause many kinds of errors
                raise SendError(f"cannot read {source}: {type(e).__name__}: {e}") from None
            copies.append(copy)
        params = {"groupId": group_id, "message": text}
        if copies:
            params["attachments"] = copies
        result = call_service(args.socket, "send", params)
    # accepted by the server, but possibly not for every member of the group
    failed = [entry.get("type") for entry in result.get("results", []) if entry.get("type") != "SUCCESS"]
    if failed:
        inf(f"not delivered to {len(failed)} members of the group: {', '.join(map(str, failed))}")
    vrb("sent:", description)
