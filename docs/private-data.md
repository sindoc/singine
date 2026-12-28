# Private data: where it is kept and how it is read

Singine and the Decision Hub (silkpage) are public repositories. Nothing personal goes
into them: no names of people you know, no birthdays, no email addresses, no account or
project ids, no tokens. The code only knows **where** such data lives, and reads it from
there at run time. This page lists every such place.

## The rule

| Kind of data | Where | Never |
|---|---|---|
| Things you told singine (birthdays, people, pictures, topics' dates) | `~/.singine/governance/` | in git |
| Who you are to Google (account, Cloud project, OAuth client, tokens) | `~/.config/singine/google/` and `~/.singine/` | in code, man pages or tests |
| The hub's own state (feeds, its token) | `~/.silkpage/` | in git |
| Examples in tests and help text | made-up names (Parisa, Leila, Bijan, Mina…) | real people |

Folders are created with mode `700` and private files written with mode `600`, by
replacing the file atomically (write `*.new`, then rename). Files that singine writes
for you to keep (exports) go where you ask, usually `~/Downloads`.

Both state folders can be moved with environment variables:

| Variable | Default | What |
|---|---|---|
| `SINGINE_GOVERNANCE` | `~/.singine/governance` | singine's state (`message.home("singine")`) |
| `SILKPAGE_STATE` | `~/.silkpage` | the hub's state (`message.home("silkpage")`) |
| `SINGINE_LIFE_DATA` | `~/ws/life-engine/data` | the topic space: topics as XML documents |
| `SINGINE_GOOGLE_CALENDAR_ACCOUNT` | `~/.config/singine/google/calendar-account.json` | owner and project of the calendar app |
| `SINGINE_GOOGLE_CALENDAR_CLIENT` | `~/.config/singine/google/calendar-oauth-client.json` | the OAuth client |
| `SINGINE_GOOGLE_CALENDAR_TOKEN` | `~/.config/singine/google/calendar-token.json` | the sign-in |

## singine: `~/.singine/governance/`

| Path | Holds | Written by | Read by |
|---|---|---|---|
| `time/birthdays.xml` | `<person name calendar month day notes/>`, each birthday in the calendar the person remembers it by | `singine calendar birthday add/remove`, the hub's Birthdays page (POST `/time/birthdays`) | `occasions.birthdays()`: the Occasions page, the time wheel, the CSV and ICS downloads |
| `time/hijri.xml` (optional) | Iran's observed first days of Hijri months, where they differ from the arithmetic | you, by hand | `occasions.observed()` |
| `time/holidays/calendars.xml` and `time/holidays/*.xml` | the public holiday calendars you follow (for example Belgium) and their days | `singine calendar holidays add/refresh` | `occasions.country_days()` |
| `time/calendar.xml` | topics' dates on the calendar, and events read from Google | the time space | `timespace` |
| `time/changes.json` | the journal of changes to topics' dates, for undo | `undo.py` | `undo.py` |
| `time/google.json` | the connected Google calendar's **secret iCal address** and sync state | `singine calendar connect` | `google_calendar.state()` |
| `people/people.db` | the master dataset of contacts and LinkedIn connections (SQLite) | `singine people import` (from LinkedIn's export and `.vcf` files you name) | `people.py`, the People pages |
| `people/pictures/` | one picture per person, named by their id | the People pages (paste, drop or choose a file; POST `/people/<id>/picture`) | GET `/people/<id>/picture` |
| `sources/*.atom` | copies of feeds read into topics (mail, commits) | `topicspace` | the topic pages |
| `inbox/`, `outbox/`, `ledger.jsonl`, `mandates/`, `results/` | messages between singine and the hub, and the record of what was done | `message.py` | `message.py` |
| `tls/` | the root CA, each party's certificate and key, the mandate signing key | `singine up` on first run | the mutual TLS between singine and the hub |
| `service.log`, `session.json` | the service's log and state | `singine up` | you |

Other files directly under `~/.singine/` (`google-photos-client-secret.json`,
`google-photos-token.json`, `photos/`, `review/`) belong to the Google Photos work and
follow the same rule.

## Google Calendar: `~/.config/singine/google/`

| File | Holds |
|---|---|
| `calendar-account.json` | `{"owner": "<your Google account>", "project": "<Cloud project id>"}`. Used only to check the OAuth client is the right one, and to name them in messages |
| `calendar-oauth-client.json` | the desktop OAuth client downloaded from Google Cloud |
| `calendar-token.json` | the refresh token from `singine calendar sign-in` |

How it is read: `google_calendar.account()`, `client()` and `refresh_token()`. If
`calendar-account.json` is missing, singine still works; it just cannot check that the
client belongs to the calendar's project. `.gitignore` also excludes these file names,
in case one is ever copied into the repository.

To set it up on a new machine:

```bash
mkdir -p -m 700 ~/.config/singine/google
cd ~/.config/singine/google
umask 077
printf '{"owner": "%s", "project": "%s"}\n' 'you@example.org' 'your-project-id' > calendar-account.json
# then save the OAuth client's JSON here as calendar-oauth-client.json, and:
singine calendar sign-in
```

The calendar's secret iCal address is given to `singine calendar connect`; left out of
the command line, it is asked for so it stays out of the shell's history.

## The Decision Hub (silkpage): `~/.silkpage/`

| Path | Holds |
|---|---|
| `token` | the bearer token for sending as silkpage (`600`) |
| `feeds/feeds.json` | the feeds you follow (Feeds page: Follow, Stop following) |
| `feeds/*.json` | what was last read from each feed |
| `inbox/`, `outbox/`, `ledger.jsonl` | its side of the messages with singine |

The hub keeps no personal data of its own beyond these: it asks singine over mutual TLS
for every page, and renders the answer. Pictures pasted on the People pages pass through
it to singine. A picture given as a link is fetched over https only, at most 3 MB.

## What leaves the machine

- **Google Calendar:** only a topic's title and dates, as private events. Reading uses the
  secret iCal address.
- **Public holiday calendars:** a plain download of Google's public `basic.ics`; nothing about
  you is sent.
- **Pictures given as a link:** one https request to that address.
- Birthdays, people and pictures do not leave the machine, except in the files you
  download yourself (`birthdays.csv`, `birthdays.ics`, `singine people export`).

## The private repository

Content (not secrets) is saved to sindoc/private-content on Bitbucket, a private
repository cloned at `~/ws/private-content` (`SINGINE_PRIVATE_CONTENT`):

```bash
singine private status          # each content path, and where it goes
singine private save --push     # copy, commit, push; people.db through SQLite's backup
singine private restore         # copy back, mode 600
```

What is saved is the list `CONTENT` in `singine/private_content.py`: the topic space
(`topics/`, `topics.csv`, `signals.rktd`, `calendar-events.csv`), birthdays, Hijri
overrides, holiday calendars, topics' dates, the undo journal, `people.db`, the pictures,
and the hub's feed list. It refuses a folder with a `content-policy` (a public code
repository) and one that pushes to the public repositories on GitHub. The private
repository's own `.gitignore` refuses keys, tokens and OAuth files as well.

## Enforced in the public repositories

singine and silkpage each have a `content-policy`: `allow` lines for code, `deny` lines for
user content wherever it is. Anything not allowed is refused. `tools/content-check.py`
applies it:

- on GitHub, on every push and pull request (`.github/workflows/content.yml`). Make the
  `content` check required on `main`.
- before each commit, after `make hooks` (`.githooks/pre-commit`).

## Before a commit

```bash
git diff --cached | grep -nE '@gmail|@[a-z]+\.(com|org)|token|secret' # anything personal?
```

Examples in tests use made-up names. If a real name or address turns up in a diff, move
it into one of the places above and read it from there.
