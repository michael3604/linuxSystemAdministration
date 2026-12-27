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
import sys

# signalSender.py is in the same folder, python always searches there. It also makes ../lib known, so it has to come first
from signalSender import MAX_VIDEO_SECONDS, SendError, ServiceError, add_common_arguments, read_captions, read_group_id, send
from messages import inf, wrn, err, set_verbose


# Function to set up and handle command-line arguments using argparse
def parse_arguments():
    class CustomFormatter(argparse.ArgumentDefaultsHelpFormatter, argparse.RawTextHelpFormatter):
        def _get_help_string(self, action):  # show only defaults that carry information, no "(default: False)"
            return action.help if action.default in (None, False) else super()._get_help_string(action)

    # allow_abbrev=False: a shortened or wrong option is an error
    parser = argparse.ArgumentParser(formatter_class=CustomFormatter, allow_abbrev=False)
    parser.description = "Sends a selection of memoriesDrawer.py to a Signal group. Reads the JSON from standard input."
    parser.epilog = f'''
technical documentation:
    group: the one in the JSON, so memoriesDrawer.py needs the option --for.
    messages
      A Signal message has only one text for all its pictures. Therefore
      1) all files without a caption are sent as one message. Text: keywords and date, e.g. "Paul, Scandinavia, 08.2024"
      2) each file with a caption is sent as a message of its own, with the caption as text.
      If all files have a caption, 1) is only the text.
      If a message fails, the others are sent nevertheless, unless the signal-cli service cannot be reached.
    exit code: 0 all messages confirmed, 1 error, 2 wrong options, {NOTHING_TO_SEND} standard input is empty
example:
    memoriesDrawer.py --for family | sendManJson.py --dryRun
'''
    add_common_arguments(parser)
    return parser.parse_args()


NOTHING_TO_SEND = 3  # exit code


def describe_period(first, last):
    '''2024-08-02 and 2024-08-14 -> 08.2024: as exact as possible, in numbers, so that no language is needed'''
    year, month, day = first.split("-")
    if first == last:
        return f"{day}.{month}.{year}"
    if first[:7] == last[:7]:  # the same month
        return f"{month}.{year}"
    if first[:4] == last[:4]:  # the same year
        return year
    return f"{first[:4]}-{last[:4]}"


def main():
    text = sys.stdin.read()
    if not text.strip():
        inf("nothing to send, standard input is empty")
        sys.exit(NOTHING_TO_SEND)
    selection = json.loads(text)
    if not selection["group"]:
        raise ValueError("the selection has no group, call memoriesDrawer.py with --for GROUP")
    # with --dryRun, the id does not have to be known yet
    group_id = None if args.dryRun else read_group_id(args.groupsFile, selection["group"])

    captions = read_captions([file["path"] for file in selection["files"]])
    title = ", ".join(selection["tags"] + [describe_period(selection["from"], selection["to"])])
    messages = [(title, [path for path in captions if not captions[path]])]  # [(text, files), ...]
    messages += [(caption, [path]) for path, caption in captions.items() if caption]

    failed = []
    for text, files in messages:
        try:
            send(args, group_id, text, files, MAX_VIDEO_SECONDS)
        except SendError as e:
            failed.append(str(e))
            if isinstance(e, ServiceError):
                break  # the other messages would fail, too
    if failed:
        wrn(f"{selection['group']}: not all of the {len(messages)} messages were sent: {failed[0]}")
        sys.exit(1)
    if not args.dryRun:
        inf(f"{selection['group']}: sent {title}, {len(captions)} files in {len(messages)} messages")


if __name__ == "__main__":
    args = parse_arguments()  # Parse arguments
    set_verbose(args.verbose)
    try:
        main()
    except (OSError, ValueError, KeyError, configparser.Error) as e:  # expected problems: one clear line and a push message
        err(f"{type(e).__name__}: {e}")
