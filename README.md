# Raindrop Daily Review mover

This repo includes a small script that moves a fixed number of **old bookmarks** from one Raindrop collection to another each day.

Typical setup:
- Source collection: your backlog / very old links
- Target collection: `Daily Review`
- Subscribe Feedly to the target collection's RSS feed

## Script

- Path: `raindrop_daily_review.py`
- Runtime: Python 3.9+
- Dependencies: none (standard library only)

## 1) Create a Raindrop token

1. In Raindrop, create a personal access token.
2. Export it:

```bash
export RAINDROP_TOKEN='your-token-here'
```

## 2) Run manually

By collection names:

```bash
python3 raindrop_daily_review.py \
  --source "Very Old" \
  --target "Daily Review" \
  --count 10 \
  --older-than-days 365
```

By numeric ids:

```bash
python3 raindrop_daily_review.py \
  --source 123456 \
  --target 789012 \
  --count 10
```

Dry run:

```bash
python3 raindrop_daily_review.py --source "Very Old" --target "Daily Review" --count 10 --dry-run
```

## 3) Schedule daily (cron)

Open crontab:

```bash
crontab -e
```

Run every day at 08:00:

```cron
0 8 * * * RAINDROP_TOKEN='your-token-here' /usr/bin/python3 /absolute/path/to/raindrop_daily_review.py --source "Very Old" --target "Daily Review" --count 10 --older-than-days 365 >> /tmp/raindrop-daily-review.log 2>&1
```

## Feedly RSS

Use the RSS URL of your `Daily Review` collection in Feedly.

If Feedly cannot fetch it, confirm:
- collection is publicly accessible (or RSS is available in your account mode)
- URL is correct
- feed is not blocked by network/privacy settings
