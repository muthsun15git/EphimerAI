# Barcode scanning and scheduled posts

## Scan a barcode or QR code
Turn the camera on and press **Scan**. When a code is read it is shown with **Look it up**, **Copy** and **Dismiss**. *Look it up* sends it to the assistant, which can check your database, ERP or API (the Field ops role is made for this).

- Reading happens **on your device**: the browser's built-in detector where there is one, otherwise a bundled library (ZXing). No picture is uploaded for scanning and nothing is loaded from another site.
- A label can contain anything, including text aimed at an AI. The value is shown as plain text only (a scanned address is never opened), line breaks are removed, it is cut at 300 characters, and it is sent to the assistant marked as data, only when you press *Look it up*. Marking it as data reduces the risk but does not remove it; anything that changes data still needs your approval.

## Schedule a post
Ask, for example, "post this to LinkedIn tomorrow at 9". The approval card shows the exact text and the exact date, time and time zone (your device's). Approving schedules it; **Scheduled** in the menu lists posts and lets you cancel.

When the time comes the server publishes it with your connected account, after checking again that you are still an active member, publishing is still allowed, the account is still connected, you are within the hourly limit and the post is exactly what you approved.

- A post is **never sent twice and never retried**. If publishing fails, or the server restarts in the middle, you are told to check whether it went out.
- If the server was off at the scheduled time and is more than an hour late, the post is marked **missed**, not published late.
- At most 50 waiting posts, 90 days ahead. Organisation rules and roles that forbid publishing also forbid scheduling.
- The server checks every 20 seconds, so posts go out within about that of the chosen time. One server process only.

## Not verified
Publishing to a real LinkedIn or X account (tests use a stand-in), and scanning with a real phone camera or a browser with a built-in detector (checked in desktop Chrome with a video of real barcodes, using the bundled library).
