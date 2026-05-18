# Cloudinary Telegram Bot Service

Standalone Python service that runs a Telegram bot, checks user access in Google Sheets, uploads received files to Cloudinary, and returns the uploaded URL back to the sender.
This project is adapted from the Airflow DAG.

## What it does

- accepts Telegram `photo` and `document` messages
- checks whether the sender is allowed using a Google Sheets worksheet
- downloads the incoming file to a temporary directory on disk
- uploads the file to Cloudinary using a unique public id with a short hash suffix
- deletes the temporary local file after upload attempt
- writes structured logs to both stdout and a rotating log file
- can be supervised from cron with a small Python control script

## Repository layout

```text
cloudinary_tg_bot_service/
  README.md
  requirements.txt
  .env.example
  service.py
  service_ctl.py
```

## Configuration

Copy `.env.example` to `.env` and fill in the values.

Required variables:

- `TELEGRAM_BOT_TOKEN`
- `CLOUDINARY_CLOUD_NAME`
- `CLOUDINARY_API_KEY`
- `CLOUDINARY_API_SECRET`
- `GSPREAD_CREDENTIALS_JSON_PATH`
- `AUTHORIZED_USERS_SPREADSHEET_ID`

Optional variables:

- `AUTHORIZED_USERS_WORKSHEET=data`
- `LOG_DIR=./var/log`
- `RUNTIME_DIR=./var/run`
- `TEMP_DIR=./var/tmp`
- `LOG_LEVEL=INFO`
- `UPLOAD_LINK_TEXT=Link for Autofiller`
- `DEFAULT_FILE_PREFIX=teaser`

## Install

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
```

## Run manually

Foreground:

```bash
python service.py
```

Start in background:

```bash
python service_ctl.py start
```

Check status:

```bash
python service_ctl.py status
```

Stop:

```bash
python service_ctl.py stop
```

## Cron supervision

Add this line to `crontab -e` so cron checks every minute whether the bot is alive and starts it if needed:

```cron
* * * * * cd /opt/cloudinary_tg_bot_service && /opt/cloudinary_tg_bot_service/.venv/bin/python service_ctl.py ensure-running >> /opt/cloudinary_tg_bot_service/var/log/cron.log 2>&1
```

## Notes

- No private spreadsheet ids, user ids, tokens, or API keys are hardcoded in code.
- Temporary files are always removed in a `finally` block after each upload attempt.
- Asset collisions are avoided by using `overwrite=false` together with a generated short hash in the Cloudinary public id.
- The bot uses Telegram long polling, so only one instance should run at a time.
