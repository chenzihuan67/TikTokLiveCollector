# TikTok LIVE Collector v2.22.0 design notes

These documents describe the frozen **v2.22.0 / Schema 3.4** source tree.

- `zh/` Chinese
- `en/` English
- `ja/` Japanese

Core terminology:
- **Collector session**: one Collector process/task and its session directory. It may traverse multiple TikTok rooms.
- **TikTok room**: TikTok's room identity. One room may appear in multiple Collector sessions.
- **CLEAN**: self-contained analytical facts with stable business semantics.
- **RAW / protocol_watch**: diagnostic protocol evidence; undecoded messages stay here.
- **Envelope**: generic Treasure/Portal business event with lifecycle stages.
