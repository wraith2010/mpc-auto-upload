# service-upload

An unattended pipeline that turns a weekly church service recording into a
YouTube video with no one at the keyboard.

The service is streamed to Twitch and recorded by OBS. Every 15 minutes a
systemd timer checks the recordings folder. For each finished recording it:

1. **Trims off the pre-service content**, finding where it ends by listening
   to the audio.
2. **Prepends** a branded intro clip.
3. **Applies** a fixed colour correction and loudness normalisation (ffmpeg).
4. **Uploads** to YouTube as **public**, titled from the date.
5. **Emails the link** (if set up) to you and the church office, asking for it
   to go in the eblast.

## The hard part: where does the service start?

The bulletin says Sunday 10:30, but services start when they start. Cutting
by the clock alone either clips the opening or leaves minutes of pre-roll in.

Before the service, a **pre-roll loops on-stream**: a few clips with music
and text over them, cycling until the service starts. The question is "when
does the loop stop playing?"
[`detect.py`](src/service_upload/detect.py) answers it from the audio:

- **It learns the loop from the recording itself.** The opening minutes are
  the pre-roll cycling, so the lag at which that audio repeats best is the
  loop length, and one cycle of it becomes this week's reference. When the
  pre-roll changes, there's nothing to update. (You can pin an exact file
  instead with `paths.preroll_reference`.)
- The recording and the reference become **log-mel spectrogram** frames,
  normalised so a different codec, bitrate or volume doesn't matter.
- Each recording frame is compared with every point in the reference loop.
  While the pre-roll plays, matches line up on a **diagonal** at a constant
  offset into the loop, wrapping at the loop seam. Averaging along that
  diagonal over two seconds removes chance matches.
- An **adaptive threshold** (Otsu) separates "this is the pre-roll" from
  "this isn't" for each recording. The trim point is the end of the last
  sustained pre-roll run with live audio after it.
- When the evidence is weak, it **refuses** rather than guessing: no
  repeating loop at the start, no pre-roll found, pre-roll still playing at
  the end of the search window, or a run too short to count.

The clock still has two jobs: it decides **where to search** (a window around
10:30), and it's the **fallback** when detection refuses. It never overrides
a confident detection.

```
               recording start                     nominal 10:30
                      |                                  |
  audio:              [ pre-roll loop … loop … lo][ live service ............ ]
                                                  ^ detected end -> cut here (minus 3 s pad)
  clock fallback:                            ^ 10:29:00 (60 s early on purpose)
  search window:      [<------ 30 min ------------------|---- 20 min ---->]
```

### How each recording is handled

| Recording | Result |
|---|---|
| Sunday, starts before 10:29 | Audio detection, with the clock as fallback, then trim |
| Sunday, starts 10:29–10:30 (the lead-in) | No trim |
| Sunday, starts after 10:30 | No trim |
| Sunday, starts > 2 h early | **Held** for review |
| Audio and clock disagree by > 15 min | **Held** for review |
| Any other day | No trim |
| Filename isn't `YYYY-MM-DD HH-MM-SS.mp4` | Ignored entirely |
| Already > 7 days old when first seen | **Skipped**: not uploaded unless you release it |

Every recording that isn't held gets the intro, colour correction and loudness
normalisation. Only the trim varies.

### Deliberate choices that look like mistakes

- **Public straight away.** Nobody reviews a video before it goes live, so an
  uncertain trim is held instead. The privacy setting is hard-coded.
- **The clock cut is 60 s *before* 10:30.** A minute of dead air is cheap.
  A clipped opening means re-rendering.
- **Colour correction is a fixed `eq` preset**, not auto-levelling. Changing
  every week looks worse than being slightly off the same way every week.
- **A file must be several minutes old *and* the same size on two
  consecutive polls.** OBS writes straight to the final filename, so
  otherwise we'd pick up a stream that's still live.
- **State is per-file with stages** (`seen → rendered → uploaded → done`,
  or `held`/`skipped`). A crash during upload resumes without re-rendering, and a
  finished upload is never repeated: a retry carries on with the same upload, so
  YouTube says how much it has, or which video it became. If YouTube no longer
  knows, the recording is held until someone looks (see [Operate](#operate)).
- **Recordings are never moved or changed.** They stay on the NAS where OBS
  put them. The state file (on backed-up storage) is what says a recording is
  done, so the share can be mounted read-only.
- **Old recordings are skipped, not uploaded.** Anything already more than
  `watch.max_age_days` (7) old when the uploader first sees it is marked
  *skipped*. That covers the backlog already on the share at install, and
  stops a mass re-upload if the state file is ever lost. Queue one from the
  dashboard to make it available for processing.

## Shorts

Short vertical clips, each approved by a person before it's published.

**From services.** After a service is uploaded, `service-upload shorts` (every
30 minutes) makes a few drafts from the original recording:

1. It transcribes the recording on this server (faster-whisper; the model,
   about 500 MB, is downloaded the first time).
2. It sends the **transcript text** to Anthropic's API, where Claude picks
   moments of about 25–35 seconds. Prayer requests, names, announcements and
   music are to be left out, but check each clip.
3. It cuts each one, crops it to 1080x1920 following the speaker, burns in
   captions and adds an ending card.

Recordings uploaded before shorts were switched on have a **Make shorts**
button. The recording has to still be in the watch folder. Making shorts again
replaces that recording's unapproved drafts.

It needs an Anthropic API key, added under **Settings** on the Shorts page
(billed per use; well under a dollar a service), or as `ANTHROPIC_API_KEY=...` in
`/etc/service-upload/env` (then `systemctl restart service-upload-web`). The one
under Settings wins if both are set. Until there is one, nothing is
made. Transcribing is slow: expect an hour or more per service, at low priority.

**Finished shorts** made elsewhere are added on the same page: a vertical mp4
of up to 3 minutes. The file is published exactly as it is.

**Reviewing.** Watch a draft, edit its title and description, and press
**Publish** (twice, to confirm). For clips cut from a service you can also move
the start and end, or change the framing, and render it again. An approval
covers the exact file you watched. Approved shorts are uploaded by
`service-upload publish`, straight away or at its next run (every 5 minutes).
They are public at once and count toward the daily upload limit. A failed
upload goes back to being a draft rather than retrying by itself: check YouTube
Studio, then publish again. No email is sent for shorts.

**Media.** The Media page holds files for shorts: an ending card (image or
clip), a logo, or finished clips to use as shorts. Choose the card and logo
under the Shorts page's settings. The files live in `/srv/video/media`, and
shorts in `/srv/video/shorts`; that mount isn't backed up.

The Shorts and Media pages can only change things when the dashboard has a
password (`WEB_PASSWORD`).

```bash
journalctl -u service-upload-shorts -e     # making drafts
journalctl -u service-upload-publish -e    # rendering edits and publishing
systemctl disable --now service-upload-shorts.timer   # stop making drafts
```

The face detection model in `src/service_upload/models/` is YuNet from the
[OpenCV Zoo](https://github.com/opencv/opencv_zoo) (MIT licence).

## Email when a service is uploaded

Set it up on the dashboard's **System** page, under *Email when a service is
uploaded*: the admin email, the distribution list (one address per line, such as
the church office), the From address, the mail server and its sign-in, and the
wording. **Save and send a test** sends a sample to the list and the admin.

| | Admin | Distribution list |
|---|---|---|
| A full service is on YouTube, with its link | a copy (Cc) | yes |
| Something went wrong | yes | no |
| A short was published | no | no |

For Gmail, use `smtp.gmail.com`, port 587, STARTTLS, and an
[app password](https://myaccount.google.com/apppasswords), not the account
password.

- The settings live in `email.json` next to the state file, readable only by
  the service account, because they include the mail password. The page never
  shows the password; leave the field blank to keep it. Changing them needs a
  dashboard password (`WEB_PASSWORD`).
- One email per video. A corrected re-upload has a new link, so it sends again
  and says which link it replaces.
- A failed email never holds up an upload. It's logged and shown on the
  recording's page, with a button to send it again.

## Email when something goes wrong

Problems go only to the admin email in the same form, even with the emails about
uploads turned off. `service-upload alerts` looks every 10 minutes and sends one
when:

- a recording is held, fails twice in a row, or can't reach YouTube for an hour;
- there's no recording 4 hours after the service was due to start
  (`schedule.alert_after_minutes`), or the recordings folder can't be read;
- shorts couldn't be made from a service, or a short failed to render or upload;
- the email with a service's link didn't reach everyone;
- an update couldn't be installed.

Each problem is emailed once. It runs apart from the uploader and doesn't need
the NAS share, so it still works when the uploader can't start. It can't help if
the container itself or its internet connection is down.

## Public site and the YouTube API audit

YouTube restricts uploads from API projects it hasn't audited to **private**,
whatever privacy status the upload asks for. To upload public or unlisted
videos, the Google Cloud project has to pass a **YouTube API Services
compliance audit**. That audit wants a public homepage, privacy policy and
terms of service that meet the
[YouTube API Developer Policies](https://developers.google.com/youtube/terms/developer-policies).

[`site/`](site/) is that site: an explainer homepage plus both legal pages,
served at <https://wraith2010.github.io/mpc-auto-upload/>. Its details (church
name, app name, contact address, URL, governing law) are in
[`site/site.json`](site/site.json). The build refuses to run while any value
is `TODO`.

1. Preview locally: `python site/build.py` writes `site/_site/`. Open
   `index.html`.
2. Publish: enable **Settings → Pages → Source: GitHub Actions**, then push.
   [`pages.yml`](.github/workflows/pages.yml) builds and deploys it.
3. Set up the dedicated Google Cloud project as described in
   [Install → step 1](#1-google-cloud-project-and-credentials-once-on-a-desktop).
   The app name, URLs and scope there have to match the site exactly.
4. Submit the
   [YouTube API Services Audit and Quota Extension Form](https://support.google.com/youtube/contact/yt_api_form)
   for **that** project.

The audit covers everything a project does with YouTube. That's why the
uploader has a project of its own, with one scope, instead of sharing the
church's general automation project (which is branded for n8n and requests
the full `youtube` scope).

Uploads ask to be public (`PRIVACY_STATUS` in
[`upload.py`](src/service_upload/upload.py)). The project has passed the
audit, so they go live as soon as they upload.

## Repository layout

```
src/service_upload/
  detect.py      audio detection (self-contained: numpy + ffmpeg)
  decision.py    filename -> plan; plan + detection -> trim
  config.py      YAML config
  state.py       per-file stage tracking (atomic JSON)
  render.py      ffmpeg command (trim, intro, eq, loudnorm)
  upload.py      YouTube resumable upload (public)
  notify.py      email with the new video's link (set up on the dashboard)
  alerts.py      email when something needs a person
  pipeline.py    one pass over the watch folder
  history.py     run history for the dashboard (SQLite next to state.json)
  checks.py      health checks shared by `check` and the dashboard
  web.py         the dashboard (`service-upload web`)
  static/        the dashboard's CSS and JavaScript, put into each page by web.py
  web_shorts.py  its Shorts and Media pages (web_common.py: shared HTML helpers)
  shorts.py      making, reviewing and publishing shorts
  transcribe.py, suggest.py, reframe.py, shortrender.py
                 speech to text, choosing clips, following the speaker, cutting
  shorts_store.py, media.py
                 shorts state and settings; the media folder
  cli.py         `service-upload` entry point
  authorize.py   `service-upload-authorize` (one-time, on a desktop)
systemd/         upload, shorts, publish, alerts and auto-deploy timers; dashboard service
deploy/          install.sh, auto-deploy.sh + ci_status.py, polkit rule for Run now
requirements.lock  exact dependency versions (see Development)
docs/            lxc-spec.md: container spec and reasoning
tests/           pytest suite (synthetic audio; no real recordings)
```

## Install

Deployment target: an unprivileged Proxmox LXC (Debian 13), service account
`svcupload`, data mount at `/srv/video`. See
[docs/lxc-spec.md](docs/lxc-spec.md) for the container settings and why
`cpuunits 50` and `backup=0` matter.

### 1. Google Cloud project and credentials (once, on a desktop)

Use a **separate Google Cloud project just for this uploader**. Don't reuse
"MPC Automation": a project has one consent screen and one audit. That
project is branded "n8n", points at another site and asks for broader
YouTube access than this tool needs.

1. In [Google Cloud Console](https://console.cloud.google.com/), create a new
   project (for example "MPC Service Uploader") and enable
   **YouTube Data API v3** in it.
2. **Google Auth Platform → Branding**, filled in to match the site exactly:

   | Field | Value |
   |---|---|
   | App name | `MPC Service Uploader` |
   | User support email | `marplepresbyteriandigital@gmail.com` |
   | Application home page | `https://wraith2010.github.io/mpc-auto-upload/` |
   | Privacy policy link | `https://wraith2010.github.io/mpc-auto-upload/privacy.html` |
   | Terms of service link | `https://wraith2010.github.io/mpc-auto-upload/terms.html` |
   | Authorized domain | `wraith2010.github.io` (verify it in Google Search Console first) |

3. **Data Access**: add **only** `https://www.googleapis.com/auth/youtube.upload`.
   The privacy policy says the tool uses this scope and nothing else; any
   other scope contradicts it in front of reviewers.
4. **Audience**: User type *External*, then **Publish app** so the status is
   *In production*. In *Testing*, Google expires refresh tokens after 7 days
   and the weekly upload would stop. An unverified production app shows a
   warning on the sign-in screen; that's expected, and you only see it once.
5. **Clients → Create client**, type *Desktop app*. Download it as
   `client_secrets.json`.
6. On a desktop with a browser:
   ```bash
   python -m venv .venv && . .venv/bin/activate
   pip install .
   service-upload-authorize --client-secrets client_secrets.json --token token.json
   ```
   Sign in as the **church's YouTube account** and grant upload access.
7. You now have `token.json`. It holds a live refresh token, so treat it like
   a password. Both files are in `.gitignore`. Never commit them.

### 2. Install on the container

```bash
apt-get install -y git
git clone https://github.com/wraith2010/mpc-auto-upload.git /opt/service-upload/src
cd /opt/service-upload/src && ./deploy/install.sh
```

The script installs ffmpeg and Python, creates `svcupload`, creates the
directories, installs into a venv at `/opt/service-upload/venv`, and writes
`/etc/service-upload/config.yaml` from
[config.example.yaml](config.example.yaml) if none exists. It also installs
the systemd units, starts the dashboard, and turns on auto-deploy (below).
Re-running it is safe; it upgrades in place.

Then put in the three files it asks for, either by uploading them on the
dashboard's **System** page (once it has a password; see below) or by copying
them in:

```
/var/lib/service-upload/client_secrets.json   (mode 600, owner svcupload)
/var/lib/service-upload/token.json            (mode 600, owner svcupload)
/srv/video/assets/intro.mp4                   (must have an audio track)
```

No pre-roll file is needed: the loop is learned from each recording.

Re-run `./deploy/install.sh` to check everything, then turn the timer on:

```bash
systemctl enable --now service-upload.timer
```

Installs and deploys never change the timer, so if you stop it
(`systemctl disable --now service-upload.timer`) it stays stopped.

### 3. Point OBS at the folder

OBS records to the NAS share `//192.168.1.200/mpcstream`, with its default
filename format (`%CCYY-%MM-%DD %hh-%mm-%ss`) and the `.mp4` container. The
Proxmox host mounts the share at `/mnt/nas/mpcstream` and passes it into the
container as `/mnt/mpcstream`, which is where the app looks for recordings
(`paths.watch_dir`):

```bash
# on the Proxmox host (use the next free mpN), then restart the CT
pct set 111 -mp1 /mnt/nas/mpcstream,mp=/mnt/mpcstream,backup=0,ro=1
```

The uploader only reads the share (`ro=1`). Files must be readable by
`svcupload` inside the container. CIFS mounts are world-readable by default
(`file_mode=0755`), which is enough; if yours isn't, add `file_mode=0644,dir_mode=0755`
to the host mount.

## Dashboard

`service-upload-web` serves a dashboard on the container at
**`http://<container-ip>:8086/`**. It shows everything the pipeline is doing:

| Page | What's on it |
|---|---|
| Overview | Anything that needs you (held recordings, with a form to release them), one queue for recordings and shorts, last upload, next service, how recent trims were found, errors this week, recent activity |
| Recordings | Every recording and its stage; open one for its trim, detection result, YouTube link and full history |
| Runs | Every timer run that did something, with counts; open one for its events and log |
| Logs | The last 500 log lines across runs, or only warnings and errors |
| System | Timer and service state, disk space, YouTube sign-in, upload `client_secrets.json`/`token.json`/`intro.mp4`, the same checks as `service-upload check`, settings |

**Run now** in the sidebar starts `service-upload.service` straight away
instead of waiting up to 15 minutes. That relies on the polkit rule in
[deploy/50-service-upload.rules](deploy/50-service-upload.rules), which lets
`svcupload` start that one unit and nothing else. `install.sh` installs it if
polkit is present (`apt-get install polkitd`).

**Process** on a recording runs the pipeline for that one file and leaves the
rest alone. It finds the trim automatically, ignores the recording's age, and
uploads when the render finishes. It won't touch a file written to in the last
hour (`watch.min_age_minutes`) or one already on YouTube, and an uncertain trim is still held.

**Correcting a trim.** Open an uploaded recording (or **Fix trim** in the list),
type the new cut point and press **Re-render and upload**. The time is measured in
the original recording, which must still be in the watch folder. YouTube can't
replace a video's file, so this makes a new public video with a new link. The
uploader isn't allowed to delete videos, so once the new one is up the Overview
links to the old one in YouTube Studio until you delete it and say so.

**Daily limit.** At most `youtube.daily_limit` (10) recordings are uploaded per
day, counted from midnight in the container's timezone; the rest wait, oldest
first. The Recordings page can change the limit for today only (0 to 100), and
its Skipped tab can queue one recording (**Queue**) or the whole backlog.

**Password.** The dashboard is open to anyone who can reach the port. To
require a password, set it in `/etc/service-upload/env`:

```
WEB_PASSWORD=something-long
```

then `systemctl restart service-upload-web`. The browser asks for a
username and password; any username works. The dashboard has no TLS, so keep it
on the church LAN or behind a VPN and don't forward the port.

**Uploading the files.** With a password set, the System page can replace
`client_secrets.json`, `token.json` and `intro.mp4`. Each upload is checked
before it replaces anything: the JSON files must be the right kind (a token
sent as `client_secrets.json` is refused), and the intro must be a video
ffprobe can read, under 10 minutes. The file it replaces is kept next to it as
`<name>.prev`. Without a password, uploading is off, because these files decide
what gets published to the channel.

History is kept in `/var/lib/service-upload/history.db` for
`dashboard.history_days` (365). Runs that found nothing are kept for 7 days.
The pipeline works without it: if the database can't be opened, runs carry on
and only the dashboard loses that run. Times are shown in the container's
timezone, so set it to local time (`timedatectl set-timezone America/New_York`).

## Continuous deployment

Push to `main` and the container updates itself, once CI has passed.

```
push to main ──► GitHub Actions: lint, tests (3.11, 3.13), ShellCheck
                         │
container, every 5 min:  ▼
  service-upload-deploy.timer ──► git fetch ──► all "test*" checks green?
                                                   │ yes
       not Sunday 07:00–14:00, no run in progress ◄┘
                         │
                         ▼
     check out the commit ─► deploy/install.sh ─► smoke test ─► deployed
                                       │ failure
                                       ▼
            reinstall the previous commit, skip the bad one until a newer commit lands
```

It's pull-based: the container polls GitHub over HTTPS. Nothing needs an
open port, an SSH key or a secret in GitHub, and a self-hosted runner (risky
on a public repo) isn't needed.

- **Only passing commits deploy.** The gate is every check run whose name
  starts with `test` ([.github/workflows/test.yml](.github/workflows/test.yml)).
  Keep new CI jobs named `test (...)` or they won't hold a deploy back.
- **Never mid-render.** It takes the same locks as a pipeline run and the shorts
  jobs, so it waits for a render or upload to finish.
- **Never during the service.** No deploys Sunday 07:00–14:00 local time.
- **Rolls back.** If `install.sh` or the smoke test fails, the previous commit
  is reinstalled and the failed one is skipped until a newer commit arrives.
- **Visible.** The dashboard's System page shows the installed commit, what
  auto-deploy is doing (waiting for CI, frozen, deployed, rolled back...) and
  the last deploy's output. A failed deploy also shows on the Overview.

Settings live in `/etc/service-upload/deploy.env` (branch, freeze window,
check prefix). The checkout it deploys from is the one you installed from
(`/opt/service-upload/src`); don't edit files there, or auto-deploy stops
and says so.

```bash
journalctl -u service-upload-deploy -e        # what it did
systemctl start service-upload-deploy         # check now instead of in 5 min
systemctl disable --now service-upload-deploy.timer   # pause auto-deploy
cat /var/lib/service-upload/deploy.json       # current deploy state
```

To deploy by hand instead: `cd /opt/service-upload/src && git pull && ./deploy/install.sh`
(or install with `AUTO_DEPLOY=0 ./deploy/install.sh` to keep the timer off).

## Operate

```bash
service-upload check            # ffmpeg/ffprobe, paths, credentials
service-upload status           # every recording and its stage
service-upload run              # one pass now (what the timer runs)
journalctl -u service-upload -e # logs
service-upload web              # the dashboard, in the foreground (normally the unit runs it)
systemctl list-timers service-upload.timer
```

(Run as `svcupload` with `SERVICE_UPLOAD_CONFIG=/etc/service-upload/config.yaml`,
or pass `-c`.)

**A recording is held.** `status` shows why. Watch the start of the
recording, choose the cut point, and release it:

```bash
service-upload release "2026-05-03 10-15-02.mp4" --trim 1104   # seconds to cut
service-upload release "2026-05-03 10-15-02.mp4" --no-trim
```

Or use the form on the dashboard's Overview page. It's processed on the
next timer run. A recording that fails 3 times in a row (render or upload)
is also held. Not being able to reach YouTube doesn't count: that's tried again
on every run for a day. **Process** then uploads the finished render without
making it again.

**It may already be on YouTube.** If an upload was cut off and YouTube can't say
whether it finished, the recording is held rather than risk publishing it twice.
Look in YouTube Studio, then use the form on the dashboard, or:

```bash
service-upload settle "2026-05-03 10-15-02.mp4" --video https://youtu.be/...   # it's there
service-upload settle "2026-05-03 10-15-02.mp4" --not-there                    # it isn't: upload it
```

**After each service upload**, check the video on YouTube: it is already public.
(Shorts are different: they wait for your approval.)

**Disk.** Renders are deleted after upload. Originals stay on the NAS,
untouched; clean them up there whenever you like (the uploader won't mind
them disappearing). A render doesn't start unless there's room on its disk for a
file the size of the recording, plus 2 GB. The System page shows that disk and
the NAS share separately, and `check` fails below 10 GB free.

**Fallbacks.** Each clock-fallback trim logs a warning with the reason
detection refused. If that happens every week, check that the recording
starts while the pre-roll is still cycling (at least two full loops before
the service) and that the pre-roll has its music in the stream mix.

**Troubleshooting `226/NAMESPACE`.** If the service fails with this status,
the container doesn't allow systemd sandboxing. Enable `nesting=1` on the CT,
or comment out the hardening block in the unit.

## Development

```bash
python -m venv .venv && . .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest
ruff check . && ruff format --check .
```

**Dependencies.** `pyproject.toml` says what's needed and `requirements.lock`
pins the exact versions, with hashes, that CI tests and the container installs.
After changing the first, or to take newer versions, regenerate the lock (leave
off `--upgrade` to change as little as possible) and let CI test it:

```bash
pip install uv
uv pip compile pyproject.toml --universal --python-version 3.11 --generate-hashes \
  --no-header --no-annotate --upgrade -o requirements.lock
```

The detection tests generate synthetic audio: a looping tone melody as the
reference, a recording that plays it, cuts off mid-loop and switches to
different pitch-drifting "live" audio over a noise floor. The reference goes
through AAC at 192k and the recording through MP3 at 64k. If there's no
system ffmpeg, the `test` extra installs `imageio-ffmpeg`, which bundles one.
Real recordings are never committed.

The YouTube client is always stubbed in tests. Nothing here talks to
YouTube except `service-upload run` with real credentials.
