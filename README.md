# X post scheduler

Publishes the 500 posts in `posts.csv` to X, one every 23 to 37 minutes, with at most 48 in any 24 hours. Running non-stop, that takes about 10 and a half days. Needs Python 3.9 or newer and nothing else.

## Set up (once)

1. Sign in at [console.x.com](https://console.x.com) and create an app with **read and write** permission.
2. Set the app's callback URL to exactly `http://127.0.0.1:8765/callback`.
3. Add credit and set a spending limit. At $0.015 per post, 500 posts cost about $7.50.
4. Copy `.env.example` to `.env` and paste in the Client ID and Client Secret.
5. Say in your X bio that posts are automated and who runs the account. X's developer policy requires this for bot accounts.

## Use

```
python scheduler.py check     # validate posts.csv
python scheduler.py preview   # see what's coming, posts nothing
python scheduler.py login     # connect your X account
python scheduler.py run       # start posting
python scheduler.py status    # see progress
```

Keep the `run` window open and the computer awake. If it stops or sleeps, posting pauses, then continues from the next post without a burst of missed ones.

Edit or delete any row in `posts.csv` before it goes out, then restart `run`. Don't reuse an id.

If the connection drops mid-post, the scheduler marks that post `unknown` and doesn't resend it, so nothing appears twice.

## Keep private

`.env` and `tokens.json` give access to your X account. Git ignores both. Never commit or share them.
