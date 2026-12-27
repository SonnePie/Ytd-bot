# YouTube Audio Telegram Bot

A Telegram bot that turns YouTube links into audio files. Send it a video link and it replies with the audio track as an MP3.

## How it works

- Built with [aiogram](https://github.com/aiogram/aiogram) and [yt-dlp](https://github.com/yt-dlp/yt-dlp).
- Audio is extracted and converted to MP3 with ffmpeg.
- Runs against a self-hosted Telegram Bot API server, which raises the upload limit from 50 MB to 2 GB.
- Uses a PO token provider (bgutil) and Node.js to get past YouTube's bot checks.
- Deployed on Railway as three services: the bot, the Bot API server, and the PO token provider.

## Notes

- Replies only to messages that contain a YouTube link; anything else is ignored.
- For personal use only. Make sure you have the right to download the content.