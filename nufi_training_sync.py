"""Import approved Nufi sentences and activate a retrained model in the running API."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
from urllib.request import Request, urlopen

from nufi_model import clean_text

FEED = "https://african-lang-mcp.azurewebsites.net/internal/nufi-training/approved"
INTERVAL_SECONDS = 300


def token_path():
    return Path(os.environ.get("NUFI_TRAINING_SYNC_TOKEN_FILE", "/home/data/.nufi-training-sync-token"))


def fetch_entries(token_file):
    token = token_file.read_text(encoding="ascii").strip()
    if not token:
        raise ValueError("Training sync token is empty.")
    request = Request(FEED, headers={"Authorization": f"Bearer {token}"})
    with urlopen(request, timeout=25) as response:
        data = response.read(8 * 1024 * 1024 + 1)
    if len(data) > 8 * 1024 * 1024:
        raise ValueError("Training feed is too large.")
    entries = json.loads(data)["entries"]
    if not isinstance(entries, list):
        raise ValueError("Invalid Nufi training feed.")
    return entries


@contextmanager
def _snapshot_lock(snapshot):
    if os.name != "posix":
        yield
        return
    import fcntl

    with snapshot.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _write_snapshot(snapshot, rows):
    stage = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=snapshot.parent, delete=False,
        ) as output:
            stage = Path(output.name)
            for sentence, sources in sorted(rows.items()):
                json.dump({"sentence": sentence, "sources": sources}, output, ensure_ascii=False,
                          separators=(",", ":"))
                output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        stage.replace(snapshot)
    finally:
        if stage is not None:
            stage.unlink(missing_ok=True)


def synchronize(snapshot, entries, current_tokens, train):
    """Merge new references and train once per distinct set of sentences."""
    with _snapshot_lock(snapshot):
        rows = {}
        with snapshot.open(encoding="utf-8") as stream:
            for line in stream:
                row = json.loads(line)
                rows[row["sentence"]] = row["sources"]

        changed = False
        added = 0
        for entry in entries:
            sentence = clean_text(entry["sentence"])
            if not any(character.isalpha() for character in sentence):
                continue
            reference = {"path": entry["path"], "type": "mcp", "reference": entry["reference"]}
            if sentence not in rows:
                rows[sentence] = []
                added += 1
            if reference not in rows[sentence]:
                rows[sentence].append(reference)
                changed = True

        active = {" ".join(tokens) for tokens in current_tokens}
        target = active | rows.keys()
        tokens = None
        model = None
        if target != active:
            tokens = [sentence.split() for sentence in sorted(target)]
            model = train(tokens)
        if changed:
            _write_snapshot(snapshot, rows)
        return added, tokens, model
