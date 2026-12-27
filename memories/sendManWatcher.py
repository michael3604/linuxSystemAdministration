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
import json
import os
import re
import socket
import subprocess
import time
from collections import defaultdict

# signalSender.py is in the same folder, python always searches there. It also makes ../lib known, so it has to come first
from signalSender import SendError, add_common_arguments, call_service, send
from messages import inf, vrb, wrn, set_verbose


# Function to set up and handle command-line arguments using argparse
def parse_arguments():
    class CustomFormatter(argparse.ArgumentDefaultsHelpFormatter, argparse.RawTextHelpFormatter):
        def _get_help_string(self, action):  # show only defaults that carry information, no "(default: False)"
            return action.help if action.default in (None, False) else super()._get_help_string(action)

    # allow_abbrev=False: a shortened or wrong option is an error
    parser = argparse.ArgumentParser(formatter_class=CustomFormatter, allow_abbrev=False)
    parser.description = "Service that answers requests for memories in Signal groups."
    parser.epilog = f'''
technical documentation:
    Waits for messages at the socket of the signal-cli service. For each request, it runs memoriesDrawer.py and passes the
    result to sendManJson.py. If the signal-cli service cannot be reached, it tries again every {RECONNECT_SECONDS} seconds.
    groups
      Only groups with request = yes in the groups file. The file is read for each message, so changes need no restart.
      The filter of the group applies to requests, too.
    requests
      julia, paul, 2020   files with all of these keywords from this year. Typing errors in the keywords are corrected
      julia, 2018, 2020   from 2018 to 2020
      !                   the usual selection of the group once more, like sendManAutoSend.bsh
      ?                   help
      The reaction to the message shows the state: {WAITING} in progress, {DONE} done, {NOT_DONE} nothing found or error
    ignored
      - messages without text, and pictures with a text, because somebody just shows them to the others
      - messages that are older than {MAX_AGE_SECONDS // 60} minutes, e.g. after a longer interruption
      - more than {MAX_PER_HOUR} requests per group and hour. The first one too many gets an answer that explains it
    security
      The text of a message is never passed to a shell, and it can only be a keyword or a year, not an option.
example, shows requests without answering them:
    sendManWatcher.py --dryRun -v
'''
    add_common_arguments(parser)
    return parser.parse_args()


# reactions to a request
WAITING = "\N{HOURGLASS WITH FLOWING SAND}"
DONE = "\N{WHITE HEAVY CHECK MARK}"  # is green, in spite of its name
NOT_DONE = "\N{CROSS MARK}"

RECONNECT_SECONDS = 10
MAX_AGE_SECONDS = 600
MAX_PER_HOUR = 10
MAX_PARTS = 10  # keywords and years in one request
NOTHING_FOUND = 3  # exit code of memoriesDrawer.py
FOLDER = os.path.dirname(os.path.realpath(__file__))  # folder of this script and the others

# The answers are read by the family, so they are in German
HELP = """So kannst du Erinnerungen anfordern: Schreibe Stichwörter, zum Beispiel Namen oder Urlaube, und Jahre, getrennt durch Kommas.
Name, Name, 2020 = Bilder mit beiden aus diesem Jahr
Name, 2018, 2020 = von 2018 bis 2020
! = eine neue zufällige Auswahl
? = diese Hilfe"""
NOTHING = "Dazu habe ich nichts gefunden: {request}\nEntweder kenne ich ein Stichwort nicht, oder es gibt keine passenden Bilder. Hilfe: ?"
TOO_MANY = f"Mehr als {MAX_PER_HOUR} Anfragen pro Stunde schaffe ich nicht. Bitte versuche es später noch einmal."
FAILED = "Das hat leider nicht geklappt."

answered = defaultdict(list)  # {name of the group: times of the requests in the last hour}
informed = set()  # groups that already got the answer TOO_MANY


def read_groups(path):
    '''{id: name} of all groups that may send requests'''
    config = configparser.ConfigParser(interpolation=None)  # None: a % has no special meaning
    with open(path, encoding="utf-8") as file:
        config.read_file(file)
    return {config[name].get("id", "").strip(): name for name in config.sections()
            if config[name].getboolean("request", fallback=False)}


def parse_request(text):
    '''"julia, paul, 2018, 2020" -> options for memoriesDrawer.py'''
    parts = [part.strip() for part in re.split(r"[,\n]", text) if part.strip()][:MAX_PARTS]
    years = sorted(part for part in parts if re.fullmatch(r"(19|20)[0-9]{2}", part))
    # --tag=... in one piece: so a text like --index can only be a keyword and never an option
    options = [f"--tag={part}" for part in parts if part not in years]
    if years:
        options += [f"--from={years[0]}", f"--to={years[-1]}"]
    return options


def send_memories(group, options):
    '''memoriesDrawer.py | sendManJson.py. Returns the answer for the group, or None if the pictures were sent'''
    drawer = [os.path.join(FOLDER, "memoriesDrawer.py"), "--for", group, "--groupsFile", args.groupsFile, "--guess", *options]
    drawn = subprocess.run(drawer, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)  # a list, so no shell is involved
    if drawn.returncode == NOTHING_FOUND:
        return NOTHING
    if drawn.returncode != 0:
        wrn(f"{group}: memoriesDrawer.py failed with exit code {drawn.returncode}. Is the filter of the group correct?")
        return FAILED
    sender = [os.path.join(FOLDER, "sendManJson.py"), "--groupsFile", args.groupsFile, "--socket", args.socket]
    if args.dryRun:
        sender.append("--dryRun")
    sent = subprocess.run(sender, input=drawn.stdout)
    return FAILED if sent.returncode != 0 else None  # sendManJson.py has already reported the error by itself


def react(emoji, group_id, author, timestamp):
    '''reacts to a message with an emoji, which replaces the previous one. A message is identified by its author and time stamp'''
    if args.dryRun:
        return
    try:
        call_service(args.socket, "sendReaction",
                     {"groupId": group_id, "emoji": emoji, "targetAuthor": author, "targetTimestamp": timestamp})
    except SendError as e:
        inf(f"reaction not sent: {e}")  # not important, the request is answered nevertheless


def handle_request(group, group_id, text, author, timestamp):
    log = " ".join(text.split())[:200]  # one line for the log
    now = time.monotonic()  # a clock that is never adjusted
    answered[group] = [moment for moment in answered[group] if now - moment < 3600]  # forget the older ones
    answered[group].append(now)
    if len(answered[group]) > MAX_PER_HOUR:
        answered[group].pop()  # does not count, otherwise the hour would start again with every message
        inf(f"{group}: too many requests, ignored: {log}")
        if group not in informed:
            informed.add(group)
            send(args, group_id, TOO_MANY)
        return
    informed.discard(group)

    inf(f"{group}: request: {log}")
    react(WAITING, group_id, author, timestamp)
    result = NOT_DONE  # stays like this if an error occurs below
    try:
        if text == "?":
            send(args, group_id, HELP)
            result = DONE
        else:
            # "!" = without options, so only the filter of the group applies
            answer = send_memories(group, [] if text == "!" else parse_request(text))
            if answer:
                send(args, group_id, answer.replace("{request}", text[:200]))
            else:
                result = DONE
    finally:  # in any case, otherwise the hourglass would stay forever
        react(result, group_id, author, timestamp)


def handle_line(line):
    '''one line of JSON from the signal-cli service'''
    message = json.loads(line)
    if message.get("method") != "receive":
        return
    envelope = message.get("params", {}).get("envelope", {})
    data = envelope.get("dataMessage") or {}  # missing for e.g. "is typing" and "has read"
    text = (data.get("message") or "").strip()
    group_id = (data.get("groupInfo") or {}).get("groupId")
    if not text or not group_id or data.get("attachments"):
        return
    group = read_groups(args.groupsFile).get(group_id)
    if not group:
        vrb("message in a group without request = yes")
        return
    age = time.time() - envelope.get("timestamp", 0) / 1000  # the time stamp is in milliseconds
    if age > MAX_AGE_SECONDS:
        inf(f"{group}: ignored, {age / 60:.0f} minutes old: {text[:200]!r}")
        return
    # the id of the author, because the phone number can be hidden
    handle_request(group, group_id, text, envelope.get("sourceUuid") or envelope.get("sourceNumber"), envelope.get("timestamp"))


def watch():
    '''waits for messages until the connection is lost'''
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.connect(args.socket)
        inf("connected, waiting for requests")
        for line in connection.makefile(encoding="utf-8"):
            try:
                handle_line(line)
            # one bad message or a failed answer must not stop the service
            except (SendError, OSError, ValueError, TypeError, AttributeError, configparser.Error) as e:
                wrn(f"request not answered: {type(e).__name__}: {e}")


if __name__ == "__main__":
    args = parse_arguments()  # Parse arguments
    set_verbose(args.verbose)
    try:
        while True:
            try:
                watch()
                inf("connection closed by the signal-cli service")
            except OSError as e:
                inf(f"cannot reach the signal-cli service: {e}")
            time.sleep(RECONNECT_SECONDS)
    except KeyboardInterrupt:  # Ctrl+C
        inf("stopped")
