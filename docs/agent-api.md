# Agent access

Your own scripts and AI agents can send a song to the computer that runs Guitar Remover,
wait for it, and collect the parts. It is **off** until you switch it on. It uses the same
engine and the same queue as the app: one song at a time, yours first.

- [Set it up](#set-it-up)
- [Use it with curl](#use-it-with-curl)
- [Reach it from your other devices](#reach-it-from-your-other-devices)
- [Endpoints](#endpoints) and [errors](#errors)
- [Limits](#limits)
- [Security](#security)

## Set it up

**In the app:** Settings → Agents. Add an agent, copy its token, then tick **Let my agents
send songs to this computer**. Access is on while the app is open.

**Without the window** (macOS and Linux, or a server with no screen):

```sh
guitar-remover api setup --name "Laptop agent" --save ~/gr-token   # downloads the model once
guitar-remover api serve                                           # Ctrl+C stops it
```

`--save` writes the token to a new file that only you can read. Without it, the token is
shown on screen once. Either way it can't be shown again, only replaced.

| Command | What it does |
|---|---|
| `api add NAME [--allow LIST] [--days N] [--save FILE]` | Adds an agent. Permissions: `submit`, `status`, `download` |
| `api agents` | Lists the agents that can sign in |
| `api rotate NAME` | Replaces its token. The old one stops working at once |
| `api revoke NAME` | Removes it, along with its jobs and results |
| `api tailscale` | Shows how to share it with your own devices |

On Windows, the downloaded app has no terminal of its own, so use Settings → Agents. The
source install also has `guitar-remover-api`, which works in a terminal:
`guitar-remover-api serve` is the same as `guitar-remover api serve`.

## Use it with curl

Keep the token out of your shell history and out of the list of running programs by letting
curl read it from a file:

```sh
printf 'header = "Authorization: Bearer %s"\n' "$(cat ~/gr-token)" > ~/gr-curl
chmod 600 ~/gr-curl
API=http://127.0.0.1:8766

# Send a file. Every part, and a backing track without the guitar.
curl -K ~/gr-curl -X POST -T song.flac "$API/v1/jobs?parts=all&leave_out=guitar&name=My%20Song"

# Ask how it's going, every few seconds, until "status" is "done".
curl -K ~/gr-curl "$API/v1/jobs/JOB_ID"

# Download one part under its own name.
curl -K ~/gr-curl -OJ "$API/v1/jobs/JOB_ID/files/bass"

# Stop it, or delete it and its results.
curl -K ~/gr-curl -X POST "$API/v1/jobs/JOB_ID/cancel"
curl -K ~/gr-curl -X DELETE "$API/v1/jobs/JOB_ID"
```

The body of the request is the audio file itself, not a form.

## Reach it from your other devices

Agent access only ever listens on `127.0.0.1`, and there is no setting to change that. To
reach it from another device, let [Tailscale Serve](https://tailscale.com/kb/1312/serve) pass
it on inside your private network. Guitar Remover never does this for you.

1. **Check who may connect.** A new tailnet lets every device reach every other. In the
   Tailscale admin console, replace that allow-all rule with grants for what you use. This one
   lets devices tagged `agent` reach port 8766 on devices tagged `music`, and nothing else:

   ```json
   {
     "grants": [
       { "src": ["tag:agent"], "dst": ["tag:music"], "ip": ["tcp:8766"] }
     ]
   }
   ```

   Rules only ever add access, so this limits nothing while an allow-all rule is still there.
2. **Share it**, on the computer that runs Guitar Remover:

   ```sh
   tailscale serve --bg --https=8766 http://127.0.0.1:8766
   tailscale serve status                 # shows the address
   tailscale serve --https=8766 off       # stops sharing
   ```

   `--bg` keeps sharing after a restart, until you turn it off.
3. **Use it** from the other device, with
   `API=https://your-computer.your-tailnet.ts.net:8766`.

Serve needs HTTPS certificates to be enabled for your tailnet. These put the computer's name
and your tailnet's name in a public certificate log, so rename the computer first if its name
says something private. The API itself stays private.

**Never use Tailscale Funnel** or open a port on your router: both are public. Requests that
arrive through Funnel are refused.

## Endpoints

Every request needs `Authorization: Bearer TOKEN`, including the description of the API
itself at `GET /v1/openapi.json` (OpenAPI 3.0).

| Request | Permission | Answer |
|---|---|---|
| `GET /v1/info` | status | Version, options and limits. `ready` is false until the model is downloaded |
| `POST /v1/jobs` | submit | `202` and the job, or `200` with `"reused": true` if you sent the same file with the same options before |
| `GET /v1/jobs` | status | Your jobs, newest first |
| `GET /v1/jobs/ID` | status | One job: `status`, `stage`, `progress` (0 to 1), `error`, `files`, `expires_at` |
| `GET /v1/jobs/ID/files/FILE` | download | The file, with its checksum in `X-Content-SHA256` |
| `POST /v1/jobs/ID/cancel` | submit | `202`. It stops within a second or so |
| `DELETE /v1/jobs/ID` | submit | `204`. Stops it if needed, and deletes its results |

Options for `POST /v1/jobs`, in the address:

| Option | Values | Default |
|---|---|---|
| `parts` | Files to make: `guitar`, `vocals`, `drums`, `bass`, `piano`, `other` (comma-separated), `all` or `none` | `guitar` |
| `leave_out` | Parts missing from the backing track, as above. `none`: no backing track | `guitar` |
| `format` | `flac`, `wav16`, `wav24`, `wav32f`, `mp3` | `flac` |
| `quality` | `fastest`, `fast`, `balanced`, `high`, `best` | `balanced` |
| `sample_rate` | `model` (44.1 kHz) or `source` (the file's own) | `model` |
| `name` | What to call the results | `Song` |

`status` is `queued`, `running`, `done`, `failed` or `cancelled`. The ids in `files` are the
names of the parts, and `backing`.

A song can be WAV, FLAC, MP3, M4A or MP4, Ogg (Vorbis or Opus), AIFF or raw AAC. Playlists, archives
and links are refused, and the API never fetches anything from an address.

## Errors

Errors are JSON: `{"error": {"code": "queue_full", "message": "…"}}`. When waiting helps, there
is a `Retry-After` header with the number of seconds.

| Status | Codes | What to do |
|---|---|---|
| 400, 411 | `bad_request`, `bad_option`, `incomplete`, `length_required` | Fix the request |
| 401 | `unauthorized` | Check the token |
| 403 | `forbidden`, `funnel_refused` | The token lacks a permission, or the request came from a web page or Funnel |
| 404, 410 | `not_found`, `gone` | It expired, was deleted, or was never yours |
| 408 | `timeout` | The upload was too slow |
| 405 | `method_not_allowed` | Use the method named in the message |
| 409 | `not_ready` | The job isn't done |
| 500 | `internal` | Something went wrong on the computer. See its log |
| 413, 415 | `too_large`, `too_long`, `results_too_large`, `unsupported_audio` | Send a different file, or ask for less |
| 429 | `rate_limited`, `hourly_limit`, `too_many_jobs`, `too_many_uploads`, `too_many_downloads`, `storage_full` | Wait for `Retry-After`, or delete old jobs |
| 503 | `queue_full`, `busy`, `disk_low`, `memory_low`, `storage_full`, `model_missing`, `stopping` | Wait for `Retry-After` |

A job can also end as `failed`, with an `error` of its own: `bad_audio`, `too_long`,
`timeout`, `out_of_memory`, `storage_full`, `interrupted` or `internal`.

## Limits

The defaults suit a small home computer. To change some, put a `limits.json` such as
`{"max_minutes": 30}` in the `agent-api` folder and start agent access again. A mistake in the
file stops it from starting, so it never runs with limits you didn't intend.

| Setting | Default | |
|---|---|---|
| `max_upload_mb` | 200 | Size of one file |
| `max_minutes` | 15 | Length of one song, measured on the decoded audio |
| `max_channels`, `min_samplerate`, `max_samplerate` | 8, 8000, 192000 | |
| `active_jobs_per_client`, `active_jobs` | 3, 8 | Waiting or running. One runs at a time |
| `jobs_per_hour` | 20 | For each agent |
| `requests_per_minute` | 120 | For each agent |
| `failed_logins_per_minute` | 30 | Everyone together. Never locks out a valid token |
| `uploads_per_client`, `uploads` | 1, 2 | At the same time |
| `downloads_per_client` | 3 | At the same time |
| `connections` | 24 | At the same time |
| `header_seconds`, `upload_seconds`, `download_seconds` | 15, 900, 1800 | Then the connection is closed |
| `job_minutes` | 60 | Running time of one job |
| `results_hours`, `failed_hours` | 24, 1 | Until a finished job is deleted |
| `stored_mb_per_client`, `stored_mb` | 3072, 6144 | Results kept, and room promised to jobs |
| `free_disk_mb` | 5120 | Always left free on the disk |
| `free_memory_mb` | 1024 | Needed to accept a job |

The `agent-api` folder is in:

- macOS: `~/Library/Application Support/GuitarRemover/Guitar Remover/`
- Windows: `%APPDATA%\GuitarRemover\Guitar Remover\`
- Linux: `~/.local/share/GuitarRemover/Guitar Remover/`

## Security

**What it protects against**

- *Someone without a token.* They learn nothing beyond the fact that something is there: no
  status, no song names, no description of the API. The token is checked before any of an
  upload is read.
- *A stolen copy of the agent list.* Tokens are 256 random bits, and only their SHA-256 hash is
  stored, in files that only you can read.
- *One agent looking at another's work.* Another agent's job looks exactly like one that
  doesn't exist, and sending a song never reveals that somebody else sent it too.
- *Spam and huge or hostile files.* See the limits above. FFmpeg may only read the uploaded
  file itself, only as an ordinary audio format, and what comes out is measured while decoding,
  whatever the file claims.
- *Files escaping.* Names from a request are never used as paths. Each job has a folder with a
  random name, and only files the job made can be downloaded.
- *Web pages.* Requests from a browser page, or for a host name that isn't yours, are refused.
- *Crashes.* Waiting jobs resume at the next start. A job that was running is tried once
  more, then given up, so a bad file can't crash the app for ever.

**What it doesn't protect against**

- *Anyone who has a token*, up to the limits and its permissions. Give each agent its own, use
  `--allow` and `--days`, and remove those you no longer use.
- *Somebody who can already act as you on this computer*, or its administrator. On Windows,
  the files rely on your user folder's own permissions.
- *A flaw in FFmpeg or PyTorch.* They aren't run in a sandbox, so only give tokens to agents you
  trust, and keep the app up to date.
- *Plain HTTP on this computer.* It never leaves the machine. Between devices, Tailscale
  encrypts it.

**What is kept.** The uploaded song is deleted as soon as its job ends. Results are deleted
after a day, or when you delete the job. Agents' songs don't go into the app's remembered
songs. If you separated the same song in the app before, an agent's job for it can finish
sooner, which hints that you have it. The log has request types, agent ids and job ids: never
tokens or song names.
