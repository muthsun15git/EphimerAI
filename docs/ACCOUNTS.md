# Accounts and sign-in

## How people get in

1. **The setup code** (`ACCESS_CODE` in `.env`) is given to people you invite. Entering it on the sign-in page opens a
   short-lived **guest** session. A guest can only talk to the assistant's scripted account setup: it never reaches the AI
   model, and no other part of the app works until an account exists.
2. The assistant **greets** the guest and asks whether to set up an account. They can say yes or tap the button.
3. **Photo:** the front camera opens and the person takes a selfie (tap the shutter or say "take photo"), then keeps or
   retakes it. The photo can be skipped.
4. **Details:** name and email (required), phone (optional).
5. The app creates the account and **emails a personal access key** such as `claw-7H3KQ-9M2XD-P4WTE-R8VNA`. The setup
   session ends. Signing in with that key is what proves the email address belongs to the person.
6. From then on they sign in with their personal key and are **never asked to register again**. After sign-in the
   assistant greets them by name, the feature **menu** appears, and on a phone the camera opens in **selfie view**.

The first person to register inherits anything configured before accounts existed (keys, connections). Everyone after
that starts with their own empty account; connections and data are never shared between accounts.

## Email setup

Set `SMTP_*` in `.env` (see `.env.example`) and restart. Any SMTP service works. Check the settings first with `python scripts/send_test_mail.py you@example.com` (from `backend/`). Some networks block outbound port 587; if the test fails with "Network is unreachable" or times out, use port 465 with `SMTP_SECURITY=ssl` (Gmail supports both). Without it the key is shown once on
screen (not emailed) and "Lost your key?" is unavailable.

## Keys

- Format: `claw-` plus four groups of five characters (about 100 bits), typed in any case, with or without dashes.
- Only a keyed hash of the key is stored, so it can't be read back from the database, by you or by anyone else.
- **Lost key:** "Lost your key?" on the sign-in page emails a new key to the account's email. The old key stops working
  only after the new one has been sent successfully, so a mail hiccup can't lock anyone out.
- **New key:** Settings > My account > "Get a new access key".
- Signing in as someone else needs their key; the setup code never opens an existing account.

## Protections

- Wrong keys are rate limited (8 failures in 10 minutes per client), and mail-sending endpoints are limited per hour.
- Registering with an email that already has an account never changes that account's key; the owner just gets a notice.
- Guest sessions last 2 hours, cannot be upgraded, and are tidied up after a day if unused.
- Profile photos are re-encoded (resized, metadata stripped) and stored on the server only.

## Camera and recordings

The camera defaults to the **selfie** view. The red button records a video clip (with sound if the microphone is
allowed, up to 3 minutes); you can preview, save to **Recordings**, or download it. Clips are private to the account.
If `ffmpeg` is installed the server also adds a duration and seek index to each saved clip (no re-encoding) so players
can show its length and scrub; without it clips still play.

## Single-owner mode

`REQUIRE_REGISTRATION=false` restores the earlier behaviour: the access code signs straight in as one shared owner,
with no accounts or email.
