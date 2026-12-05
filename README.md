# BCN flat alerts

Watches Barcelona agency websites every 30 minutes and sends each new rental that
fits your criteria to Telegram. A flat is sent once and never again.

## Setup (about 15 minutes)

### 1. Create the Telegram bot
1. In Telegram, open a chat with **@BotFather**, send `/newbot`, pick a name.
   It gives you a **token**. Treat it like a password: never paste it in a chat, email or file.
2. Open a chat with your new bot and send it any message (for example "hi").
3. In a browser open `https://api.telegram.org/bot<TOKEN>/getUpdates`
   and copy the number after `"chat":{"id":`. That is your **chat id**.

### 2. Put it on GitHub (runs free, with your computer off)
1. Create a free account on github.com and a new **private** repository.
2. Upload every file of this folder, including the `.github` folder.
3. Repository > Settings > Secrets and variables > Actions > New repository secret.
   Add `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`.
4. Actions tab > "BCN flat alerts" > Run workflow.
   The first run only memorises what is already published and sends nothing.
   From the second run on you receive only new flats.

### Or run it on your own computer
```
pip install -r requirements.txt
export TELEGRAM_BOT_TOKEN=...   TELEGRAM_CHAT_ID=...
python flats.py --test-telegram
python flats.py
```
Then schedule `python flats.py` every 30 minutes (cron on Mac/Linux, Task Scheduler on Windows).

## Change what you are looking for
Edit the `criteria` block at the top of `config.yaml`: maximum rent, bedrooms, m2, zones.

## Add an agency
1. `python flats.py --probe "https://agency.com/their-rental-page"`
2. Look at the printed links, find the ones that are individual flats.
3. Add a block to `config.yaml` with the page and a `link_pattern` that matches only those links.
4. `python flats.py --dry-run --only "Agency name"` to check.

Sites that load their listings with JavaScript show no flat links in step 1 and will not work with this tool.

## What it tells you when something breaks
If an agency returns no listings three runs in a row, you get a warning on Telegram.
That usually means the site was redesigned and its `link_pattern` needs updating.

## Limits to know
- Only page 1 of each agency is read. A new flat that the site does not show on page 1 is missed.
- Price, bedrooms and m2 are read from free text and can be wrong. When a value cannot be read,
  the flat is still sent with a "?" so nothing is lost silently.
- It respects each site's robots.txt and waits 2 seconds between requests.
