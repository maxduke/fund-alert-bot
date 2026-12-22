# VPS Deployment

[English](deployment.md) | [简体中文](deployment.zh-CN.md)

This guide runs `fund-alert-bot` as a small Docker Compose service on a VPS.
The production compose file uses the published container image and stores local
SQLite data under the deployment directory.

`fund-alert-bot` is separate from `rsi6_monitor_bot`. Keep the two bots in
separate directories, use separate Telegram bot tokens, use separate data
volumes, and do not share a SQLite database between them.

Recommended layout:

```text
/opt/rsi6_monitor_bot
/opt/fund-alert-bot
```

## 1. Install Docker

On an Ubuntu VPS, install Docker Engine and the Compose plugin from Docker's
official packages:

```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "${UBUNTU_CODENAME:-$VERSION_CODENAME}") stable" | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null
sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
```

Confirm Docker Compose is available:

```bash
docker compose version
```

## 2. Create The Deployment Directory

Create a dedicated directory for this bot:

```bash
sudo mkdir -p /opt/fund-alert-bot/data
sudo chown -R "$USER":"$USER" /opt/fund-alert-bot
cd /opt/fund-alert-bot
chmod 700 data
```

Copy `deploy/docker-compose.prod.yml` from this repository to:

```text
/opt/fund-alert-bot/docker-compose.yml
```

Copy `.env.example` from this repository to:

```text
/opt/fund-alert-bot/.env
```

Record the owner IDs of the deployment directory:

```bash
(
set -eu
BOT_OWNER_UID="$(id -u)"
BOT_OWNER_GID="$(id -g)"
if [ "$BOT_OWNER_UID" -eq 0 ] || [ "$BOT_OWNER_GID" -eq 0 ]; then
  echo "Use a non-root deployment account." >&2
  exit 1
fi
printf 'BOT_UID=%s\nBOT_GID=%s\n' "$BOT_OWNER_UID" "$BOT_OWNER_GID"
)
```

Run these steps from a dedicated non-root deployment account. If either test
fails, stop and switch to that account; never configure the bot as `0:0`.

## 3. Create `.env`

Edit `/opt/fund-alert-bot/.env` and replace placeholders with this bot's
settings:

```bash
nano /opt/fund-alert-bot/.env
chmod 600 /opt/fund-alert-bot/.env
```

Use a Telegram bot token dedicated to `fund-alert-bot`. Do not reuse the token
from `rsi6_monitor_bot`.

Minimum configuration:

```dotenv
TELEGRAM_BOT_TOKEN=replace-with-fund-alert-bot-token
TELEGRAM_ALLOWED_USER_IDS=123456789
BOT_LANGUAGE=zh-CN
BOT_UID=1000
BOT_GID=1000
SQLITE_PATH=/app/data/fund_alert_bot.sqlite3
TZ=Asia/Shanghai
AFTER_CLOSE_CHECK_TIME=17:10
BEFORE_CLOSE_CHECK_TIME=14:50
DCA_REMINDER_TIME=09:30
FUND_NAV_PROCESS_TIME=08:30
```

Replace `123456789` with at least one authorized numeric Telegram user ID; use
commas for multiple IDs. Commands are accepted only in private chats. An empty
allowlist is valid only when Bark, ntfy, or webhook is enabled; startup otherwise
fails instead of running reminder jobs with no recipient.

`BOT_LANGUAGE` controls all user-facing replies, buttons, and notification
channels. Supported values are `zh-CN` and `en`; restart the container after a
change. Telegram command names remain English.

Replace `BOT_UID` and `BOT_GID` with the two values printed by `id -u` and
`id -g`. Compose uses them for the non-root bot process so it can write the
host-owned `data` directory. A mismatch prevents SQLite from opening; do not
work around it with world-writable permissions.

Keep `.env` on the VPS only. Do not commit real secrets.

### Optional Hithink (Tonghuashun) official API provider

To replace the Eastmoney ETF `qfq` daily history and feeder-fund unit NAV feeds
without enabling the paid Eastmoney proxy, set these values in `.env` and
restart:

```dotenv
MARKET_DATA_PROVIDER=hithink
HITHINK_FINANCE_API_KEY=replace-with-hithink-api-key
HITHINK_BASE_URL=https://fuyao.aicubes.cn
HITHINK_TIMEOUT_SECONDS=15
HITHINK_RETRIES=3
HITHINK_RETRY_DELAY_SECONDS=0.5
```

When `MARKET_DATA_PROVIDER=hithink` is active, `AKSHARE_PROXY_ENABLED` is not
installed even if left enabled. Hithink handles ETF `qfq` daily history,
feeder-fund unit NAV, A-share unadjusted history, and exchange-listed index
history; intraday ETF pre-alerts use Tencent (`qt.gtimg.cn`, real exchange
quote timestamp), unadjusted ETF daily history uses Sina, the CN trading
calendar stays on Sina, index valuations stay on CSI official XLS files, and
fund-type verification stays on Xueqiu. On a provider switch, cached `market_daily_history` rows for a
series are atomically replaced once the full-window fetch from the new source
succeeds. Keep `HITHINK_FINANCE_API_KEY` only in `.env` with mode `600` and
never commit it.

### Optional paid Eastmoney proxy

Leave the proxy disabled unless you have a valid paid token. If Eastmoney rate
limits the bot, add these values to the VPS `.env` and restart:

```dotenv
AKSHARE_PROXY_ENABLED=true
AKSHARE_PROXY_AUTH_TOKEN=your-paid-token
AKSHARE_PROXY_RETRY=1
AKSHARE_HISTORY_CACHE_TTL_SECONDS=300
```

At startup, before the first lazy AKShare import, the bot checks the token's
balance. It installs the patch only for a valid positive balance. A zero,
invalid, or unverifiable balance leaves the patch disabled, uses direct data
sources, and sends a warning through the enabled notification channels;
recharge or fix the token and restart the container. The container already includes the pinned
[`akshare-proxy-patch==0.5.1`](https://github.com/HelloYie/akshare-proxy-patch);
no runtime `pip install` is needed. The vendor's balance endpoint is currently
HTTP-only: setting `AKSHARE_PROXY_ENABLED=true` sends the reusable token in a
plaintext URL that may be visible to network intermediaries and provider/access
logs. Enable it only if you explicitly accept that risk and trust the network
path; prefer a vendor-supported HTTPS endpoint with header/body credentials
when available. The bot hooks only its Eastmoney domains and keeps the patch's
concurrent `fast` mode off. A low retry count and the bot's
short in-process caches are intentional cost controls. With the proxy enabled,
the patch owns retries for paid Eastmoney requests and the provider calls each
Eastmoney operation once. Each proxy attempt uses the patch's five-second
timeout; `AKSHARE_REQUEST_TIMEOUT_SECONDS` only applies when a request has no
timeout of its own. Other data sources keep their normal retry budget. Do not
put the token in Compose files, shell history, logs, or Git. ETF, index, and
stock realtime lookups use one bounded per-symbol request; the bot does not call
AKShare's full-market paginated spot endpoints. If the proxy and fallback sources
are unavailable, the bot sends a data-unavailable notice and does not consume a
drawdown tier or fabricate a price.

## 4. Log In To GHCR If Needed

The production Compose file requires an explicit immutable image tag in
`BOT_IMAGE_TAG`; use the full commit SHA published by GitHub Actions, for
example:

```dotenv
BOT_IMAGE_TAG=sha-0123456789abcdef0123456789abcdef01234567
```

If the image is private, log in with a GitHub token that has permission to read
packages:

```bash
echo "$GHCR_TOKEN" | docker login ghcr.io -u maxduke --password-stdin
```

If the image is public, this step can be skipped.

## 5. Start The Bot

From `/opt/fund-alert-bot`, pull the image and start the service:

```bash
grep -Eq '^BOT_IMAGE_TAG=sha-[0-9a-f]{40}$' .env
docker compose config >/dev/null
docker compose pull
docker compose up -d
```

Verify that the configured process can write its data directory before relying
on scheduled reminders:

```bash
docker compose run --rm --entrypoint sh fund-alert-bot -c 'test -w /app/data'
```

The image health check expects the scheduler to update
`data/fund_alert_bot.sqlite3.heartbeat` at least once per minute. Confirm the
container is healthy before relying on reminders:

```bash
docker compose ps
```

The check fails when the heartbeat is older than three minutes.

Follow logs:

```bash
docker compose logs -f
```

Stop following logs with `Ctrl+C`; the container keeps running.

## Updating

Before the first update that uses `BOT_UID` and `BOT_GID`, run `id -u` and
`id -g`, add those values to `.env`, and give that same account ownership of
the existing database directory:

```bash
(
set -eu
cd /opt/fund-alert-bot
BOT_OWNER_UID="$(id -u)"
BOT_OWNER_GID="$(id -g)"
if [ "$BOT_OWNER_UID" -eq 0 ] || [ "$BOT_OWNER_GID" -eq 0 ]; then
  echo "Use a non-root deployment account." >&2
  exit 1
fi
printf 'BOT_UID=%s\nBOT_GID=%s\n' "$BOT_OWNER_UID" "$BOT_OWNER_GID"
nano .env
curl -fsSL \
  https://raw.githubusercontent.com/maxduke/fund-alert-bot/main/deploy/docker-compose.prod.yml \
  -o docker-compose.yml.new
docker compose -f docker-compose.yml.new config >/dev/null
mv docker-compose.yml.new docker-compose.yml
docker compose stop
sudo chown -R "$BOT_OWNER_UID:$BOT_OWNER_GID" data
)
```

The download and validation above install the current production Compose file
before ownership changes. Do not run the ownership step with an older Compose
file that lacks the configured `user` value.

The production Compose file refuses to start when either setting is missing;
this prevents an upgrade from silently making an existing SQLite database
unwritable.

Edit `.env` and set `BOT_IMAGE_TAG` to the new published `sha-<full-commit>`
tag. Keep the previous value so it can be restored if the health check fails.
Then pull the pinned image, recreate the container, and verify data access:

```bash
grep -Eq '^BOT_IMAGE_TAG=sha-[0-9a-f]{40}$' .env
docker compose config >/dev/null
docker compose pull
docker compose up -d
docker compose run --rm --entrypoint sh fund-alert-bot -c 'test -w /app/data'
```

Check logs after updating:

```bash
docker compose logs -f
```

## Backing Up SQLite

The SQLite database lives at:

```text
/opt/fund-alert-bot/data/fund_alert_bot.sqlite3
```

For a simple consistent backup, stop the service, copy the database, then start
the service again:

```bash
set -Eeuo pipefail
cd /opt/fund-alert-bot
mkdir -p backups
chmod 700 backups
umask 077
backup="backups/fund_alert_bot-$(date +%F-%H%M%S).sqlite3"
restart=1
restart_service() {
  status=$?
  if [ "$restart" -eq 1 ] && ! docker compose up -d; then
    echo "Failed to restart fund-alert-bot; check Docker immediately." >&2
    status=1
  fi
  exit "$status"
}
trap restart_service EXIT
docker compose stop
cp data/fund_alert_bot.sqlite3 "$backup"
test "$(sqlite3 "$backup" 'PRAGMA integrity_check;')" = "ok"
age -r "$AGE_RECIPIENT" -o "$backup.age" "$backup"
test -s "$backup.age"
rclone copyto "$backup.age" "remote:fund-alert-bot-backups/$(basename "$backup.age")"
rclone check "$backup.age" \
  "remote:fund-alert-bot-backups/$(basename "$backup.age")" --download
rm -f "$backup"
docker compose up -d
restart=0
```

If any step fails, the exit trap attempts to restart the service. Encryption or
upload failures leave the plaintext copy for investigation; remove it manually
only after fixing the failure and confirming the encrypted backup is safe.

Use a scheduled job to run this backup at least daily. `AGE_RECIPIENT` is the
public recipient; keep its private identity outside the VPS (for example in an
offline password manager). Never put the private identity in the repository,
Compose file, shell history, or logs. `remote:` above is an example encrypted
off-site storage configured in `rclone`.

At least monthly, perform a restore drill on a separate machine or directory:

```bash
mkdir -m 700 restore-drill
rclone copy remote:fund-alert-bot-backups/ restore-drill/
age -d -i /secure/offline-age-identity.txt \
  -o restore-drill/fund_alert_bot.sqlite3 \
  restore-drill/fund_alert_bot-YYYY-MM-DD-HHMMSS.sqlite3.age
sqlite3 restore-drill/fund_alert_bot.sqlite3 'PRAGMA integrity_check;'
```

Proceed only when SQLite prints `ok`; record the drill date and tested backup.

To roll back an application image, restore the previous `BOT_IMAGE_TAG` in
`.env`, run `docker compose pull && docker compose up -d`, and inspect logs.

## Running Alongside `rsi6_monitor_bot`

Run the two bots as independent services:

```text
/opt/rsi6_monitor_bot
/opt/fund-alert-bot
```

Recommended separation:

- Use a different Telegram bot token for each bot.
- Use a different Compose project directory for each bot.
- Use a different data volume for each bot.
- Do not share a SQLite database.

Example:

```text
/opt/rsi6_monitor_bot/data
/opt/fund-alert-bot/data
```

This keeps RSI6 alerts owned by `rsi6_monitor_bot` and drawdown, DCA, and
Price-Gain reminders owned by `fund-alert-bot`.
