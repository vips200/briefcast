# Deploying Briefcast to Google Cloud Run

This guide puts the Briefcast API on the internet with
[Cloud Run](https://cloud.google.com/run), Google's service that runs a
container for you and gives it an `https://` address. It's written for a Mac
and uses the `gcloud` command-line tool for everything.

**Read [Before you rely on it: saved files disappear](#before-you-rely-on-it-saved-files-disappear)
first.** As built today, finished mp3s and job history are lost whenever
Cloud Run restarts the container.

What you'll end up with:

- A public URL like `https://briefcast-abc123-uc.a.run.app`
- Your two secrets (the Gemini key and your Briefcast API keys) stored in
  Google **Secret Manager**, never shown on screen, put in a command, or saved
  in a file
- Your own bearer-token check guarding every `/v1` and `/files` route, plus
  the limits from Stage 6a: no private/local URLs, at most 100,000 characters
  per briefing, at most 10 briefings per API key per hour

## 0. What it costs

- **Cloud Run** has a monthly free allowance. One small instance that
  scales to zero when nobody uses it usually stays within it or costs very
  little, but Google needs a billing account (a card) on file anyway.
- **Gemini** use is billed to your Gemini key, as it is locally. The free tier
  is about 20 requests per day per model, and each briefing uses about 2.
- **Set a budget alert** so a surprise can't grow quietly: in the Cloud
  Console go to *Billing → Budgets & alerts → Create budget*, for example
  $5 with emails at 50% and 100%.

## 1. Install and sign in to gcloud (one time)

```bash
brew install --cask gcloud-cli
```

(On older Homebrew the cask was called `google-cloud-sdk`.) Then open a new
Terminal window and sign in. This opens your browser:

```bash
gcloud auth login
```

## 2. Create a project

A *project* is Google Cloud's folder for everything that belongs to one app.
Project IDs are global, so add something unique (lowercase, digits, dashes):

```bash
gcloud projects create briefcast-terry-1234
gcloud config set project briefcast-terry-1234
```

Link a billing account (Cloud Run needs one, even on the free tier). The
easiest way is the Console: *Billing → Link a billing account* for the new
project. Or from the terminal:

```bash
gcloud billing accounts list
gcloud billing projects link briefcast-terry-1234 --billing-account=XXXXXX-XXXXXX-XXXXXX
```

Pick a region close to you and save it as the default, so later commands
don't need `--region`:

```bash
gcloud config set run/region us-central1
```

Turn on the services we use (takes a minute):

```bash
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com secretmanager.googleapis.com
```

## 3. Store the two secrets in Secret Manager

The app reads `GEMINI_API_KEY` and `BRIEFCAST_API_KEYS` from environment
variables only. On Cloud Run, those variables are filled in from Secret
Manager when the container starts, so the values never appear in your shell
history, in the image, or in the Cloud Run settings page.

**The Gemini key.** `read -s` asks for it without showing what you paste and
without saving it to your shell history (this is zsh, the Mac default):

```bash
read -rs "GEMINI_KEY?Paste your Gemini API key, then press Return: "; echo
```

```bash
printf %s "$GEMINI_KEY" | gcloud secrets create gemini-api-key --data-file=-
```

```bash
unset GEMINI_KEY
```

`--data-file=-` means "read the value from what's piped in", and `printf %s`
avoids adding a newline to the end of the key.

**Your Briefcast API keys.** These are the bearer tokens that callers must
send. Let the computer make a long random one and store it directly, so you
never have to see or copy it:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32), end='')" | gcloud secrets create briefcast-api-keys --data-file=-
```

When you need the key (to call the API, or to give it to someone), read it
back:

```bash
gcloud secrets versions access latest --secret=briefcast-api-keys
```

To give out more than one key later, add a new *version* holding a
comma-separated list (`key1,key2`); the app splits on commas. New versions
are picked up the next time you deploy.

## 4. Make an identity for the app

Cloud Run runs the container as a *service account* (a robot user). We make
one just for Briefcast and allow it to read exactly these two secrets, and
nothing else in your project:

```bash
gcloud iam service-accounts create briefcast-run --display-name="Briefcast on Cloud Run"
```

```bash
PROJECT=$(gcloud config get-value project)
for s in gemini-api-key briefcast-api-keys; do
  gcloud secrets add-iam-policy-binding $s \
    --member="serviceAccount:briefcast-run@$PROJECT.iam.gserviceaccount.com" \
    --role="roles/secretmanager.secretAccessor"
done
```

## 4b. Make a bucket for the mp3s

Cloud Run's own disk is wiped on every restart (see the last section), so the
mp3s go into a private Cloud Storage bucket instead. Bucket names are global,
so we add the project ID. `--public-access-prevention` makes sure nothing in
it can ever be made public by mistake:

```bash
PROJECT=$(gcloud config get-value project)
gcloud storage buckets create gs://briefcast-audio-$PROJECT --location=us-central1 \
  --uniform-bucket-level-access --public-access-prevention
```

Let the app's service account read and write files in that bucket only:

```bash
gcloud storage buckets add-iam-policy-binding gs://briefcast-audio-$PROJECT \
  --member="serviceAccount:briefcast-run@$PROJECT.iam.gserviceaccount.com" \
  --role="roles/storage.objectUser"
```

Use the same region for the bucket as for Cloud Run.

## 5. Deploy

From the Briefcast folder:

```bash
cd ~/briefcast
```

```bash
gcloud run deploy briefcast \
  --source . \
  --service-account="briefcast-run@$(gcloud config get-value project).iam.gserviceaccount.com" \
  --set-secrets="GEMINI_API_KEY=gemini-api-key:latest,BRIEFCAST_API_KEYS=briefcast-api-keys:latest" \
  --allow-unauthenticated \
  --max-instances=1 \
  --no-cpu-throttling \
  --memory=1Gi \
  --timeout=300 \
  --execution-environment=gen2 \
  --add-volume="name=output,type=cloud-storage,bucket=briefcast-audio-$(gcloud config get-value project),mount-options=uid=1000;gid=1000" \
  --add-volume-mount="volume=output,mount-path=/mnt/output" \
  --update-env-vars="OUTPUT_DIR=/mnt/output"
```

`--source .` uploads this folder (minus everything in `.gcloudignore`, which
keeps your `.env` on your Mac), builds the `Dockerfile` with Cloud Build, and
starts it. The first run asks to create an Artifact Registry repository for
the image; say yes. Building takes a few minutes.

What the options mean, and why they matter here:

| Option | Why |
| --- | --- |
| `--allow-unauthenticated` | Lets the internet *reach* the app. That's what we want: Briefcast checks its own bearer tokens on every `/v1` and `/files` request. Only `/health` is open. |
| `--max-instances=1` | **Required.** The job queue lives in one process's memory, and SQLite is a file inside one container. A second instance would have its own separate queue, database, and rate-limit counts. |
| `--no-cpu-throttling` | **Required.** By default Cloud Run only gives the container CPU while it's answering a request. Briefcast answers `202` immediately and does the work afterwards in a background thread, which would otherwise freeze. This switches to instance-based billing: you pay while the instance is up (it still scales to zero after a while with no traffic). |
| `--memory=1Gi` | Room for ffmpeg, plus the saved files, which live in memory on Cloud Run (see below). |
| `--timeout=300` | Matches the app's 5-minute cap per briefing. |
| `--execution-environment=gen2` | Needed for mounting a bucket. |
| `--add-volume`, `--add-volume-mount` | Mount the bucket as the folder `/mnt/output`. `uid=1000;gid=1000` makes it writable by the app's non-root user (from the Dockerfile). |
| `--update-env-vars=OUTPUT_DIR=/mnt/output` | Tells the app to save mp3s there. `update` adds to the existing settings; `--set-env-vars` would replace them all and wipe `PUBLIC_BASE_URL`. |

## 6. Tell the app its public address

The deploy prints a *Service URL* like
`https://briefcast-123456789.us-central1.run.app`. The app needs it in
`PUBLIC_BASE_URL` so the `audio_url` in each job points there instead of
`http://127.0.0.1:8000`. Copy it from the deploy output:

```bash
URL=https://briefcast-PASTE-YOURS.run.app
```

(Cloud Run also answers on an older-style address like
`https://briefcast-abc123-uc.a.run.app`; both work.)

```bash
gcloud run services update briefcast --update-env-vars="PUBLIC_BASE_URL=$URL"
```

## 7. Try it

```bash
curl $URL/health
```

```bash
KEY=$(gcloud secrets versions access latest --secret=briefcast-api-keys | cut -d, -f1)
curl -X POST $URL/v1/briefings \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"inputs": ["https://en.wikipedia.org/wiki/Heat_pump"], "minutes": 2}'
```

That returns an `id`. Check on it (it takes 1-2 minutes) and, once
`status` is `done`, download the mp3 from the `audio_url`:

```bash
curl -H "Authorization: Bearer $KEY" $URL/v1/briefings/PASTE_THE_ID
```

```bash
curl -H "Authorization: Bearer $KEY" -o briefing.mp3 $URL/files/PASTE_THE_ID.mp3
```

Logs (the job started/done/failed lines) are in the Console under *Cloud Run →
briefcast → Logs*, or:

```bash
gcloud run services logs read briefcast --limit=50
```

**Updating:** after changing code, redeploy just the code. Every setting
(secrets, the bucket mount, `PUBLIC_BASE_URL`, limits) is kept:

```bash
gcloud run deploy briefcast --source .
```

**Changing limits:** they're ordinary settings, e.g.

```bash
gcloud run services update briefcast --update-env-vars="RATE_LIMIT_PER_HOUR=20,MAX_INPUT_CHARS=50000"
```

## 8. Your own domain (optional)

Cloud Run *domain mappings* give a domain free, auto-renewing HTTPS without
a paid load balancer. They're a beta feature and only some regions have
them (us-east1 and us-central1 do). This is how `briefcast.dev` (bought on
Porkbun) was set up:

1. **Prove you own it.** `gcloud domains verify briefcast.dev` opens Google
   Search Console (use the same Google account as gcloud). Pick *Domain*,
   copy the `google-site-verification=...` text, add it in Porkbun as a
   **TXT** record with an empty host, wait a few minutes, click *Verify*.
   Leave that TXT record in place: Google re-checks it.
2. **Map it** (needs `gcloud components install beta` once):

   ```bash
   gcloud beta run domain-mappings create --service briefcast --domain briefcast.dev --region us-east1
   ```

   It prints the DNS records to add.
3. **DNS in Porkbun** (*Domain Management → DNS*): delete the parking
   records (ALIAS and `*` CNAME to `pixie.porkbun.com`), then add, all with
   an empty host: **A** `216.239.32.21`, `216.239.34.21`, `216.239.36.21`,
   `216.239.38.21`, and optionally **AAAA** `2001:4860:4802:32::15`,
   `…:34::15`, `…:36::15`, `…:38::15` for IPv6.
4. **Wait for the certificate** (15 minutes to a few hours). Check with
   `gcloud beta run domain-mappings describe --domain briefcast.dev --region us-east1`
   until it says Ready, or until `curl https://briefcast.dev/health` works.
   `.dev` domains only work over HTTPS, so nothing loads before that.
5. **Only then** point the app at it, so feed episodes never link to an
   address that doesn't work yet:

   ```bash
   gcloud run services update briefcast --region us-east1 --update-env-vars="PUBLIC_BASE_URL=https://briefcast.dev"
   ```

The `run.app` address keeps working too. Feed tokens don't depend on the
address, so podcast apps already following the old feed URL keep getting
new episodes (their mp3 links now point at the new domain). `GET /v1/feed`
hands out the new address from then on.

## 9. Payments with Stripe

**Skip this during free early access** (but do set `BILLING_EXEMPT_KEYS`, see
the next section). Payments stay off until `BILLING_ENABLED=true`.

With payments on, each API key gets `FREE_EPISODES` (10) episodes, then needs the
"Briefcast Monthly" subscription ($7/month); see `billing.py`. Test mode
and live mode differ only in three values: the secret key, the webhook
secret, and the price id.

**Store the two Stripe secrets** (typed in hidden, never shown or saved):

```bash
read -rs "SK?Paste the Stripe secret key (sk_test_...), then Return: "; echo
printf %s "$SK" | gcloud secrets create stripe-secret-key --data-file=-; unset SK
```

```bash
read -rs "WH?Paste the webhook signing secret (whsec_...), then Return: "; echo
printf %s "$WH" | gcloud secrets create stripe-webhook-secret --data-file=-; unset WH
```

Let the app read them:

```bash
PROJECT=$(gcloud config get-value project)
for s in stripe-secret-key stripe-webhook-secret; do
  gcloud secrets add-iam-policy-binding $s \
    --member="serviceAccount:briefcast-run@$PROJECT.iam.gserviceaccount.com" \
    --role="roles/secretmanager.secretAccessor"
done
```

**Connect them, plus the price and your exemption.** `--update-*` keeps
every other setting; never use `--set-env-vars` or `--set-secrets` here.
`BILLING_EXEMPT_KEYS` holds the sha256 hash of your own key (the command
below computes it without showing the key):

```bash
EXEMPT=$(gcloud secrets versions access latest --secret=briefcast-api-keys | cut -d, -f1 | tr -d '\n' | shasum -a 256 | cut -d' ' -f1)
gcloud run services update briefcast --region us-east1 \
  --update-secrets="STRIPE_SECRET_KEY=stripe-secret-key:latest,STRIPE_WEBHOOK_SECRET=stripe-webhook-secret:latest" \
  --update-env-vars="STRIPE_PRICE_ID=price_PASTE_YOURS,BILLING_EXEMPT_KEYS=$EXEMPT"
```

The startup log then says `Stripe mode: test`. **Going live later:** create
the same product, price and webhook in Stripe's live mode, add new versions
of the two secrets (`gcloud secrets versions add stripe-secret-key
--data-file=-`, same hidden-input steps), and update `STRIPE_PRICE_ID`. No
code changes.

## 10. Free early access checklist

**Before deploying:**

- Set your own key's exemption, or it stops at 10 episodes. This computes the
  hash without showing the key:

  ```bash
  EXEMPT=$(gcloud secrets versions access latest --secret=briefcast-api-keys | cut -d, -f1 | tr -d '\n' | shasum -a 256 | cut -d' ' -f1)
  gcloud run services update briefcast --region us-east1 --update-env-vars="BILLING_EXEMPT_KEYS=$EXEMPT"
  ```

- Make sure `hello@briefcast.dev` (`CONTACT_EMAIL`) receives mail.
- Set `DAILY_EPISODE_LIMIT` to what your Gemini budget allows (default 50).
- Publish `packages/briefcast-mcp` to PyPI first, or the page's setup command
  won't work.

**After deploying, before announcing:**

- `GET /v1/account` with your key says `"plan": "unlimited"`.
- Sign up 4 times from one network: the 4th gets 429. A phone on mobile data
  must still work. If everyone shares one limit, or nobody hits it, the
  `X-Forwarded-For` handling in `signup.py` needs changing.
- Follow a brand-new empty feed in Apple Podcasts on a real iPhone.
- Prove the keys survive a restart: sign up, deploy, and check the key still
  works. They live only in SQLite, so the Litestream backup is now essential.

Stop new keys at any time, without a deploy:

```bash
gcloud run services update briefcast --region us-east1 --update-env-vars="SIGNUPS_OPEN=false"
```

Revoke a key (abuse, or a lost key, after which they can sign up again):

```bash
curl -X POST -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"email": "person@example.com"}' https://briefcast.dev/v1/admin/keys/revoke
```

Delete everything about a user, for a privacy request. **This can't be undone**,
and it works by email or, with `key_hash`, by the sha256 of their key:

```bash
curl -X POST -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"email": "person@example.com"}' https://briefcast.dev/v1/admin/users/delete
```

Emails you send to users or the waitlist must end with the unsubscribe line
in `CLAUDE.md`, and marketing emails also need a postal address.

## Before you rely on it: saved files disappear

Cloud Run containers have no lasting disk. Anything the app writes, meaning
the mp3s in `output/` and the SQLite database in `data/`, lives **in the
container's memory** and is **gone when the container stops**. Cloud Run
stops it when nobody has used it for a while (scale to zero), on every
deploy, and occasionally for maintenance. After that:

- Old job ids give `404` and their mp3s are gone.
- Job history and the hourly rate-limit counts start from zero.
- Saved files also use up the container's memory (about 2 MB per 3-minute mp3).

**Already done if you followed step 4b and 5: option C below.** mp3s are
safe in the bucket (B), and the image's start script runs Litestream, which
keeps the job records (SQLite) backed up in the same bucket (C). Nothing to
set up: it finds the bucket `briefcast-audio-<project id>` by itself.

Jobs still work fine while the container is up, so a caller who downloads the
mp3 soon after it's done won't notice. But it isn't a place to keep things.

### The options

| Option | Effort | Cost | Keeps mp3s | Keeps job history |
| --- | --- | --- | --- | --- |
| **A. Do nothing** (today) | none | free | until restart | until restart |
| **B. Mount a Cloud Storage bucket as `output/`** | settings only, no code | pennies (storage is ~$0.02 per GB per month) | yes | no |
| **C. B + Litestream copying SQLite to the bucket** | small: change the start command, add a config file | pennies | yes | yes |
| **D. Move jobs to Firestore or Cloud SQL** | real code changes | Firestore: free tier; Cloud SQL: about $10+/month | yes | yes |

**What Briefcast uses: C.** (B came first, Litestream was added later.)

**B** is the simplest and cheapest real fix. Cloud Run can mount a Cloud
Storage bucket as a folder (*Cloud Storage FUSE*), so the app keeps writing
mp3s to a folder exactly as today, and they land in the bucket. No code
changes, just a bucket, a permission, and three options on deploy
(`--add-volume`, `--add-volume-mount`, and `OUTPUT_DIR` pointing at the mount).
The catch: the SQLite job records still reset on restart, and `/files/{id}.mp3`
looks the job up in SQLite first. So after a restart the mp3 is safe in the
bucket (you can get it from the Console), but not through the API for that
old job id.

**Don't put the SQLite file itself on the bucket mount.** Cloud Storage isn't
a real disk: it has no file locking and rewrites the whole file on every
change, which can corrupt a database.

**C** fixes job history too: [Litestream](https://litestream.io) is a small
program that runs next to the app, streams every SQLite change to the bucket,
and restores the database when a new container starts. SQLite stays SQLite,
and our code doesn't change. This only works with one instance, which we
already require.

How it's wired: `start.sh` (the image's start command) runs the API inside
`litestream replicate`, using `litestream.yml`. The backup lives in the
bucket under `litestream/`. Changes are copied within about a second, and
the last ones are uploaded when Cloud Run stops the container. One caution:
during a deploy the old and new containers run side by side for a moment, so
**don't deploy while a briefing is running** (it would be cut off anyway).

To check the backup is there:

```bash
gcloud storage ls -r gs://briefcast-audio-$(gcloud config get-value project)/litestream/ | head
```

**D** is what you'd do to run more than one instance or for heavy traffic.
For a personal or small-team API, it's more moving parts than Briefcast needs
right now.
