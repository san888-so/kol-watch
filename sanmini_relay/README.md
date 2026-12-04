# fb_relay — Facebook pages that need a login

Some KOL pages can only be seen when logged in (ม้าเฉียว's
`facebook.com/machaodohoon` is age-restricted), so every scraper KOL Watch
pays for gets `not_available`. `fb_relay.py` runs on **sanmini** with a
**spare FB account**, reads those pages 4 times a day and pushes the posts
to KOL Watch (`POST /api/relay_posts`). The hourly scan then treats them like
any other channel: keyword match, LINE card, AI reviewer.

```
sanmini cron 08:20 12:20 16:20 20:20 (+0–15 min random)
  └─ fb_relay.py run ──push──▶ KOL Watch /api/relay_posts ──▶ relay_post table
                                       hourly scan ◀── collectors → relay.collect()
```

Which channels go through here: KOL Watch setting `relay_channels`
(JSON list of profile URLs). Status: `GET /api/relay_status`.

## Log in the spare account (first time, and whenever it logs out)

Never use anyone's real account. Run on a Mac with a screen (e.g. the Air):

```bash
cd ~/Desktop/Claude\ Code/kol_watch/sanmini_relay
python3 fb_relay.py login --copy-to sanmini
```

Chrome opens on facebook.com/login → log in with the spare account (do any
code / checkpoint FB asks). When the login is detected the cookies are saved
and copied to sanmini. Then check from sanmini:

```bash
ssh sanmini 'cd ~/so-fb-relay && /usr/bin/python3 fb_relay.py check'
ssh sanmini 'cd ~/so-fb-relay && /usr/bin/python3 fb_relay.py run --dry'
```

The spare account should **follow** the pages it reads.

## When it breaks

The channel shows under "❌ เช็กไม่ได้" in the hourly report with a reason
starting `relay:`:

| reason | fix |
|---|---|
| ยังไม่มีข้อมูลจากตัวดึงบน sanmini | the spare account has not logged in yet → log in (above) |
| บัญชี FB สำรองหลุดล็อกอิน | log in again (above) |
| ไม่ได้ส่งข้อมูลมา N ชม. | sanmini off or cron stopped → `ssh sanmini 'tail ~/so-fb-relay/run.log'` |
| เพจเปิดไม่ได้แม้ล็อกอินแล้ว | page deleted / hidden / blocked the spare account |
| อ่านโพสต์ไม่ออก | FB changed its page; fix `read_page` / scrapekit `_dig_posts` |

Files on sanmini: `~/so-fb-relay/fb_relay.py`, log `~/so-fb-relay/run.log`,
config `~/.kolwatch/fb_relay.json` (API key), cookies
`~/.kolwatch/fb_relay_cookies.json`, Chrome profile
`~/.scrapekit/fb-relay-profile`. Needs `~/scrapekit` (already there).

---

# sheet_relay — the client's KOL sheet for the daily content-status report

On 23 Nov 2026 the client closed "anyone with the link" on their sheet
(`1O6ls0…`), so the report's logged-out download got 401. `sheet_relay.py`
runs on **sanmini** with a **read-only Google Sheets token** from San's
account, reads the `Content Status` tab every hour 08:40–16:40 and pushes the
rows to KOL Watch (`POST /api/dca_rows`). The 10:00 and 16:00 report uses
rows up to `dca_relay_max_age_h` (6 h) old. The sheet's sharing is never
changed and nothing is made public. Status: `GET /api/dca_relay_status`.

The token can only read Sheets (no Gmail, Drive, writing or admin). Revoke
at myaccount.google.com/permissions.

## Get the token (once, and again if it is revoked)

1. Google Cloud console → a project → **APIs & Services**: enable the
   **Google Sheets API**; OAuth consent screen = **Internal** (sociology.asia,
   so the token does not expire after 7 days); **Credentials → Create
   credentials → OAuth client ID → Desktop app** → download the JSON.
2. On a Mac with a browser:

```bash
cd ~/Desktop/Claude\ Code/kol_watch/sanmini_relay
python3 sheet_relay.py auth --client ~/Downloads/client_secret_XXXX.json --copy-to sanmini
```

3. Check from sanmini:

```bash
ssh sanmini 'cd ~/so-fb-relay && /usr/bin/python3 sheet_relay.py check'
```

Files on sanmini: `~/so-fb-relay/sheet_relay.py`, log
`~/so-fb-relay/sheet.log`, config `~/.kolwatch/sheet_relay.json`, token
`~/.kolwatch/sheet_relay_token.json`. Cron `40 8-16 * * *`.
