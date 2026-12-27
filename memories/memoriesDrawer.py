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
import difflib
import json
import os
import random
import re
import shlex
import sys
import unicodedata
from collections import defaultdict
from datetime import datetime

# the messages library is shared by all scripts of the repository: ../lib, seen from the folder of this script
sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "lib"))
from messages import inf, vrb, wrn, err, set_verbose  # noqa: E402


# Function to set up and handle command-line arguments using argparse
def parse_arguments():
    class CustomFormatter(argparse.ArgumentDefaultsHelpFormatter, argparse.RawTextHelpFormatter):
        def _get_help_string(self, action):  # show only defaults that carry information, no "(default: False)"
            return action.help if action.default in (None, False, []) else super()._get_help_string(action)

    parser = argparse.ArgumentParser(formatter_class=CustomFormatter, allow_abbrev=False)  # False: a shortened or wrong option is an error
    parser.description = "Draws random pictures and videos that belong together and writes them as JSON to standard output."
    parser.epilog = f'''
technical documentation:
    Reads the index of memoriesIndexer.py. Files that are in the index but no longer exist are ignored.
    names of keywords
      - Upper/lower case does not matter. A name means the keyword and everything below it: people means all persons.
      - If a name exists several times, the parent can be added: "people|Paul".
    kind "tags"
      1) draw a random file, 2) draw one or more of its keywords, 3) add random files that have all of these keywords.
      If too few files have all drawn keywords, only one of them is used, then another file is drawn.
      With --tag, only files with these keywords take part. They are sent even if there are fewer than --count.
      With --tags, the number of keywords is more important than the number of files: if no combination has --count files,
      one with at least --minFiles is used. Only if there is none either, one keyword less is drawn.
    kind "untagged"
      Used instead of "tags" if the random file has no keyword that may be drawn: adds the files of the same sort that
      were taken closest in time, because they probably show the same occasion. Pictures taken within {BURST_SECONDS} seconds
      of a chosen one (bursts) are used only if there are not enough others. Not used with --tag, --tags or --drawFrom.
    kind "years"
      1) draw a random file that shows a person, 2) draw one or more of the persons on it,
      3) from the files that show all of them, one file each from random, different years.
      If this is not possible with any person, one of the other kinds is used. Not used with --tag, --tags or --drawFrom.
    groups file, see --for
      [grandparents]
      id     = <signal group id, not used by this script>
      filter = --without private --tag Paul --tags 1-2 --notDraw Emma
      filter can contain any option of this script. It is put in front of the options of the command line.
    output, files sorted by date
      {{"group": "grandparents", "kind": "tags", "tags": ["Paul", "Scandinavia"], "from": "2024-08-02", "to": "2024-08-14",
       "files": [{{"path": "/mnt/memories/Lightroom/2024/08/02/a.jpg", "type": "image", "taken": "2024-08-02T19:30:14"}}]}}
      group is null without --for. For the kind untagged, tags is an empty list.
    exit code: 0 with a result. Nothing on standard output: 1 error, 2 wrong options, {NOTHING_FOUND} no file or keyword matches
    messages: on standard error. Only errors and warnings cause a push message, not exit code {NOTHING_FOUND}.
examples:
    memoriesDrawer.py --for grandparents | sendManJson.py
    memoriesDrawer.py --tag julia --tag paol --year 2020 --guess
'''
    def positive(text):  # type of the numeric options
        number = int(text)
        if number < 1:
            raise argparse.ArgumentTypeError("must be at least 1")
        return number

    def percent(text):
        number = int(text)
        if not 0 <= number <= 100:
            raise argparse.ArgumentTypeError("must be between 0 and 100")
        return number

    def number_range(text):  # "2" -> (2, 2), "1-3" -> (1, 3)
        match = re.fullmatch(r"(\d+)(?:-(\d+))?", text)
        first, last = (int(match[1]), int(match[2] or match[1])) if match else (0, 0)
        if not 1 <= first <= last:
            raise argparse.ArgumentTypeError("must be a number like 2 or a range like 1-3")
        return first, last

    def period(text):
        if not re.fullmatch(r"\d{4}(-\d{2}(-\d{2})?)?", text):
            raise argparse.ArgumentTypeError("must be yyyy, yyyy-mm or yyyy-mm-dd")
        return text

    parser.add_argument('--index', default='/var/lib/memories/index.json', help='index file')
    parser.add_argument('--groupsFile', default='/etc/3604/sendMan/groups.conf', help='file with the settings of all groups')
    parser.add_argument('--for', dest='group', metavar='GROUP', help='apply the filter of this group and write its name into the result')
    parser.add_argument('--count', type=positive, default=8, help='number of files; kind "years" may return fewer')
    parser.add_argument('--tag', action='append', default=[], metavar='NAME', help='every file must have this keyword, repeatable')
    parser.add_argument('--tags', type=number_range, metavar='N',
                        help='number of keywords including --tag, the others are drawn. 1-3: a random number from 1 to 3.\n'
                             'Without this option: one or two, or only those given with --tag')
    parser.add_argument('--minFiles', type=positive, default=3, help='with --tags: accept a combination with fewer than --count, but at least this many files')
    parser.add_argument('--guess', action='store_true', help='correct typing errors in --tag')
    parser.add_argument('--drawFrom', metavar='NAME', help='draw only keywords below this one, e.g. people')
    parser.add_argument('--notDraw', action='append', default=['technical'], metavar='NAME',
                        help='never draw this keyword or those below it, repeatable. Its files can still be sent, see --without')
    parser.add_argument('--without', action='append', default=[], metavar='NAME', help='never send files with this keyword, repeatable')
    parser.add_argument('--year', type=period, help='same as --from and --to with this year')
    parser.add_argument('--from', dest='first', type=period, metavar='DATE', help='yyyy, yyyy-mm or yyyy-mm-dd')
    parser.add_argument('--to', dest='last', type=period, metavar='DATE', help='like --from, including this day, month or year')
    parser.add_argument('--pick', choices=['image', 'day', 'month', 'year'], default='image',
                        help='how the first file is drawn: any file, or first a random day, month or year\n'
                             'and then a file of it, so that periods with many files are not preferred')
    parser.add_argument('--spread', choices=['image', 'day', 'year'], default='image',
                        help='how the other files are drawn:\n'
                             'image: each file equally often. The fewest repetitions\n'
                             'day:   each day equally often. Less often several files of the same day\n'
                             'year:  each year equally often. Files of years with few files are repeated often')
    parser.add_argument('--yearsChance', type=percent, default=30, metavar='PERCENT', help='how often the kind "years" is used')
    parser.add_argument('--maxPeople', type=positive, default=2, help='kind "years": draw one up to this many persons')
    parser.add_argument('--minYears', type=positive, default=4, help='kind "years": at least this many different years')
    parser.add_argument('--peopleGroup', default='people', help='parent keyword of all persons')
    parser.add_argument('--maxVideoMB', type=positive, default=1000,
                        help='ignore larger videos, because it takes too long to reduce them before sending')
    parser.add_argument('--seed', help='any text; the same text gives the same result, for testing')
    parser.add_argument('--listTags', action='store_true', help='only show all keywords with number of files and years')
    parser.add_argument('-v', '--verbose', action='store_true', help='enable verbose output')

    args = parser.parse_args()
    if args.group:  # read the options again, this time with those of the group in front
        args = parser.parse_args(shlex.split(read_group_filter(args.groupsFile, args.group)) + sys.argv[1:])
    if args.year:
        args.first = args.last = args.year
    return args


ATTEMPTS = 300  # how many random files are tried before giving up
BURST_SECONDS = 60
SIMILARITY = 0.7  # --guess: 1 = identical, 0 = nothing in common. paol/paul = 0.75
NOTHING_FOUND = 3  # exit code


class NothingFound(Exception):
    '''no error, there is just no matching file'''


def normalise(text):
    '''one spelling for comparing: lower case, and umlauts always stored the same way (macOS and Linux differ)'''
    return unicodedata.normalize("NFC", text).strip().casefold()


class Tag:
    '''one keyword with its parents, e.g. people|Paul'''

    def __init__(self, text):
        levels = [level.strip() for level in unicodedata.normalize("NFC", text).split("|")]
        self.name = levels[-1]  # Paul
        self.path = "|".join(levels)  # people|Paul
        self.key = normalise(self.path)  # people|paul, for comparing
        # everything this keyword can be called, with the correct spelling: {"people": "people", "paul": "Paul", "people|paul": "Paul"}
        self.names = {}
        for number, level in enumerate(levels, start=1):
            self.names[normalise(level)] = level
            self.names[normalise("|".join(levels[:number]))] = level


class File:
    def __init__(self, entry):
        self.path = entry["path"]
        self.type = entry["type"]  # image or video
        self.taken = entry["taken"]  # 2024-08-02T19:30:14
        self.day, self.month, self.year = self.taken[:10], self.taken[:7], self.taken[:4]
        tags = [Tag(text) for text in entry["tags"]]
        self.tags = {tag.key: tag for tag in tags}
        self.names = {name for tag in tags for name in tag.names}  # everything its keywords can be called


# ---------------------------------------------------------------- reading

def read_group_filter(path, group):
    config = configparser.ConfigParser(interpolation=None)  # None: a % has no special meaning
    with open(path, encoding="utf-8") as file:
        config.read_file(file)
    if group not in config:
        raise RuntimeError(f"no group [{group}] in {path}")
    return config[group].get("filter", "")


def read_files(path, max_video_bytes):
    with open(path, encoding="utf-8") as file:
        entries = json.load(file)["files"]
    files = []
    missing = 0
    for entry in entries:
        try:
            size = os.path.getsize(entry["path"])
        except FileNotFoundError:
            missing += 1
            continue
        if entry["type"] != "video" or size <= max_video_bytes:
            files.append(File(entry))
        else:
            vrb(f"too large, {size // 1000000} MB:", entry["path"])
    if missing > len(entries) / 2 or not entries:
        raise RuntimeError(f"{missing} of the {len(entries)} files in the index do not exist. Is the folder mounted?")
    vrb(f"{len(files)} files, {missing} missing")
    too_large = len(entries) - missing - len(files)
    if too_large:  # always shown, otherwise nobody knows why a video is never sent
        inf(f"{too_large} videos ignored, because they are larger than --maxVideoMB ({max_video_bytes // 1000000})")
    return files


# ---------------------------------------------------------------- filter

def resolve(name, known, guess):
    '''the name as it is used for comparing, or None if there is no such keyword'''
    name = normalise(name)
    if name in known:
        return name
    similar = difflib.get_close_matches(name, known, n=1, cutoff=SIMILARITY) if guess else []
    return similar[0] if similar else None


def apply_filter(files, args):
    '''(files that may be sent, correct spelling of the keywords in --tag)'''
    known = {}  # {name for comparing: correct spelling} of all keywords
    for file in files:
        for tag in file.tags.values():
            known.update(tag.names)

    for name in args.without:
        if normalise(name) not in known:
            wrn(f"--without {name}: there is no such keyword")
    unwanted = {normalise(name) for name in args.without}

    wanted = {}  # a dictionary instead of a list, so that a name given twice counts once
    for name in args.tag:
        found = resolve(name, known, args.guess)
        if not found:
            raise NothingFound(f"unknown keyword: {name}")
        wanted[found] = known[found]

    files = [file for file in files
             if not unwanted & file.names  # & = names in both sets
             and wanted.keys() <= file.names  # <= : all wanted names are in the names of the file
             # compare only as many characters as were given: "2020" with the first four of "2020-03-14"
             and (not args.first or file.day[:len(args.first)] >= args.first)
             and (not args.last or file.day[:len(args.last)] <= args.last)]
    if not files:
        raise NothingFound("no file matches")
    return files, sorted(set(wanted.values()), key=normalise)


# ---------------------------------------------------------------- choice

def is_person(tag, args):
    group = normalise(args.peopleGroup)
    return group in tag.names and normalise(tag.name) != group


def drawable_tags(file, args):
    '''the keywords of a file that may be drawn'''
    never = {normalise(name) for name in args.notDraw}
    only = normalise(args.drawFrom) if args.drawFrom else None
    return [tag for tag in file.tags.values()
            if not never & tag.names.keys()
            # the group itself is no useful subject, in case it was assigned directly to a file
            and normalise(tag.name) not in (normalise(args.peopleGroup), only)
            and (not only or only in tag.names)]


def draw_file(files, pick, rng):
    '''the random start, see --pick'''
    if pick != "image":
        period = rng.choice(sorted({getattr(file, pick) for file in files}))  # getattr(file, "month") = file.month
        files = [file for file in files if getattr(file, pick) == period]
    return rng.choice(files)


def draw_tags(tags, number, rng):
    '''"number" of these keywords, or all of them if there are fewer'''
    tags = sorted(tags, key=lambda tag: tag.key)
    return rng.sample(tags, min(number, len(tags)))


def with_all(files, tags):
    '''the files that have all of these keywords'''
    return [file for file in files if all(tag.key in file.tags for tag in tags)]


def take_turns(groups, rng):
    '''[[a1, a2, a3], [b1]] -> a1, b1, a2, a3: one of each group per round, the groups in random order'''
    groups = [list(group) for group in groups]
    result = []
    while groups:
        rng.shuffle(groups)
        for group in groups:
            result.append(group.pop(0))
        groups = [group for group in groups if group]  # drop the empty ones
    return result


def group_by(files, attribute):
    groups = defaultdict(list)
    for file in files:
        groups[getattr(file, attribute)].append(file)
    return list(groups.values())


def spread(files, count, by, rng):
    '''choose "count" files at random, see --spread'''
    if by == "image":
        return rng.sample(files, min(count, len(files)))
    days = group_by(files, "day")
    for day in days:
        rng.shuffle(day)
    if by == "year":  # one list per year, in which the days take turns
        years = defaultdict(list)
        for day in days:
            years[day[0].year].append(day)
        days = [take_turns(year, rng) for year in years.values()]
    return take_turns(days, rng)[:count]


def closest_in_time(start, others, count):
    '''"count" files, starting with "start", then the ones taken closest to it'''
    def seconds(file, other):
        return abs((datetime.fromisoformat(file.taken) - datetime.fromisoformat(other.taken)).total_seconds())

    chosen, bursts = [start], []
    for file in sorted(others, key=lambda file: (seconds(file, start), file.path)):
        if len(chosen) == count:
            break
        if any(seconds(file, other) <= BURST_SECONDS for other in chosen):
            bursts.append(file)  # nearly the same picture, keep it in reserve
        else:
            chosen.append(file)
    return (chosen + bursts)[:count]


def draw_exactly(files, drawable, number, args, rng):
    '''draws "number" keywords in addition to the fixed ones: (keywords, files), or None if no combination has enough files'''
    reserve = None
    for _ in range(ATTEMPTS):
        start = draw_file(files, args.pick, rng)
        tags = draw_tags(drawable[start], number, rng)
        if len(tags) < number:
            continue  # this file has too few keywords, draw another one
        found = with_all(files, tags)
        if len(found) >= args.count:
            return tags, found
        if len(found) >= args.minFiles and not reserve:
            reserve = tags, found  # not perfect, is used if nothing better is found
    return reserve


def select_normal(files, fixed, args, rng):
    '''kinds "tags" and "untagged": (kind, names of the keywords, files). fixed = keywords of --tag, all files have them'''
    drawable = {file: [tag for tag in drawable_tags(file, args) if tag.name not in fixed] for file in files}

    if args.tags:
        wanted = rng.randint(*args.tags)  # (1, 3): a random number from 1 to 3, both included
        for number in range(wanted - len(fixed), 0, -1):  # e.g. 2, 1: with fewer keywords only if necessary
            drawn = draw_exactly(files, drawable, number, args, rng)
            if drawn:
                tags, found = drawn
                return "tags", fixed + [tag.name for tag in tags], spread(found, args.count, args.spread, rng)
            inf(f"no {len(fixed) + number} keywords have {args.minFiles} files in common, trying fewer keywords")
    if fixed:
        return "tags", fixed, spread(files, args.count, args.spread, rng)

    untagged = [file for file in files if not drawable[file]]
    for _ in range(ATTEMPTS):
        start = draw_file(files, args.pick, rng)
        if not drawable[start]:
            if not args.drawFrom and len(untagged) >= args.count:
                return "untagged", [], closest_in_time(start, [file for file in untagged if file is not start], args.count)
            continue  # draw another file
        tags = draw_tags(drawable[start], rng.randint(1, 2), rng)
        # first all drawn keywords together, then each one alone
        for attempt in [tags] + ([[tag] for tag in tags] if len(tags) > 1 else []):
            found = with_all(files, attempt)
            if len(found) >= args.count:
                others = [file for file in found if file is not start]
                return "tags", [tag.name for tag in attempt], [start] + spread(others, args.count - 1, args.spread, rng)
        vrb("too few files for", " + ".join(tag.path for tag in tags))
    raise NothingFound(f"no keyword with at least {args.count} files, see --listTags")


def select_years(files, args, rng):
    '''kind "years": (kind, names of the persons, files), or None'''
    persons = {file: [tag for tag in drawable_tags(file, args) if is_person(tag, args)] for file in files}
    candidates = [file for file in files if persons[file]]
    for _ in range(ATTEMPTS if candidates else 0):
        tags = draw_tags(persons[draw_file(candidates, args.pick, rng)], rng.randint(1, args.maxPeople), rng)
        found = with_all(files, tags)
        chosen = {}  # {year: file}
        for file in spread(found, len(found), args.spread, rng):  # all files in random order
            chosen.setdefault(file.year, file)  # keeps only the first file of each year
        if len(chosen) >= args.minYears:
            return "years", [tag.name for tag in tags], list(chosen.values())[:args.count]
    vrb(f"no person with at least {args.minYears} years, using another kind instead")
    return None


def list_tags(files, args, output):
    found = defaultdict(list)
    for file in files:
        for tag in file.tags.values():
            found[tag.path].append((tag, file))
    for path in sorted(found, key=normalise):
        years = sorted({file.year for _, file in found[path]})
        tag, file = found[path][0]
        note = "person" if is_person(tag, args) else "" if tag in drawable_tags(file, args) else "not drawn"
        print(f"{len(found[path]):7}  {years[0]}-{years[-1]}  {note:9}  {path}", file=output)
    print(f"{sum(not drawable_tags(file, args) for file in files):7}  files without a keyword that may be drawn", file=output)


def main(args, output):
    files, fixed = apply_filter(read_files(args.index, args.maxVideoMB * 1000000), args)
    if args.listTags:
        list_tags(files, args, output)
        return
    rng = random.Random(args.seed)  # without --seed this is really random
    selection = None
    if not fixed and not args.tags and not args.drawFrom and rng.randrange(100) < args.yearsChance:
        selection = select_years(files, args, rng)
    kind, tags, chosen = selection or select_normal(files, fixed, args, rng)

    chosen.sort(key=lambda file: (file.taken, file.path))
    json.dump({
        "group": args.group,
        "kind": kind,
        "tags": tags,
        "from": chosen[0].day,
        "to": chosen[-1].day,
        "files": [{"path": file.path, "type": file.type, "taken": file.taken} for file in chosen],
    }, output, ensure_ascii=False, indent=2)
    print(file=output)  # line break at the end
    vrb(f"{kind}: {' + '.join(tags) or 'no keywords'}, {len(chosen)} files")


if __name__ == "__main__":
    try:
        args = parse_arguments()  # Parse arguments
        # standard output is reserved for the result, because the next program reads it. inf() and vrb() of the messages
        # library print to standard output, too, so it is redirected to standard error here
        output, sys.stdout = sys.stdout, sys.stderr
        set_verbose(args.verbose)
        main(args, output)
    except NothingFound as e:
        inf(e)
        sys.exit(NOTHING_FOUND)
    except (OSError, RuntimeError, ValueError, KeyError, configparser.Error) as e:  # expected problems: one clear line and a push message
        err(f"{type(e).__name__}: {e}")
