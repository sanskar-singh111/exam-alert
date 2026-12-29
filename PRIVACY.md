# Privacy

This is about the Telegram bot **ResultPing** ([@ResultPing_bot](https://t.me/ResultPing_bot)),
which runs the code in this repository.

**Unofficial.** ResultPing is a free, personal project. It is not affiliated with the
Railway Recruitment Boards (RRB), the Union Public Service Commission (UPSC), the
Institute of Banking Personnel Selection (IBPS), the Reserve Bank of India (RBI), Indian
Railways or any government body. Always confirm a notice on the official website.

## What is stored

Only what the bot needs to send you the notices you asked for:

- your Telegram **chat ID** (a number Telegram gives every chat)
- your **filters**: the exam boards, CENs, exams, regions and stages you chose with
  `/exam`, `/follow`, `/region`, `/category` or `/all`
- **when** you started using the bot and when you last changed your filters
- whether you **blocked** the bot
- which notices were **sent to you**, with the Telegram message ID of each (so you never
  get the same notice twice, and so the region list in a message can be updated)

Not stored: your name, username, phone number, profile photo or the text of your messages.

If you write to the bot while it isn't open to you, nothing about you is stored. The
owner only gets a note with your chat ID if you send `/start`, so they can let you in.

## Why

Only to send you the notices that match your filters. Nothing is sold, shared or used
for ads. There are no analytics or tracking.

## Where

On one server (a virtual machine) in a Microsoft Azure data centre in India. Only the
owner can log in to it.

## How long

- **Until you send `/stop`.** That deletes your chat ID, your filters and your list of
  sent notices at once, and the bot sends you nothing more.
- **If you block the bot**, it stops sending and deletes your data after 30 days.
- **Server logs** record your chat ID and the command name (for example `/follow`), never
  what you typed after it. They are deleted automatically within about a month.
- **If the owner let you in by name** (`/allow`), your chat ID also stays on the allow
  list until the owner removes it with `/deny`. Ask by email if you want that.
- **Daily backups** of the database are kept for about 7 days (deleted by a nightly
  cleanup, so up to 8 days). Data you deleted can stay in a backup that long.

## Telegram

Your messages to the bot go through Telegram, which handles them under its own
[privacy policy](https://telegram.org/privacy).

## Changes

If this page changes, the new version is published here, in this repository. Its history
shows every change.

## Contact

Questions or a request about your data: **isanskarsingh06@gmail.com**
