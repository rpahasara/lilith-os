"""DEV acceptance stub of the productivity discord_notifier: appends each message to a synthetic sink file."""
import os
from pathlib import Path


def send_discord(message):
    sink = Path(os.environ["HOME"]) / "a4-discord-sink.txt"
    with open(sink, "a", encoding="utf-8") as fh:
        fh.write(message.replace("\n", " | ") + "\n")
