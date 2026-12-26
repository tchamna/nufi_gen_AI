import json

from nufi_model import clean_text
from nufi_training_sync import synchronize


def test_validated_sync_trains_once_and_preserves_all_source_refs(tmp_path):
    snapshot = tmp_path / "nufi-training-corpus.jsonl"
    snapshot.write_text('{"sentence":"nufi","sources":[]}\n', encoding="utf-8")
    first = {"sentence": "Nufi yi\u0304", "path": "Phrasebook", "reference": "phrase-1"}
    duplicate = {"sentence": "nufi yī", "path": "Dictionary", "reference": "example-1"}
    trained = []

    def train(tokens):
        trained.append(tokens)
        return object()

    added, tokens, model = synchronize(snapshot, [first, duplicate], [["nufi"]], train)
    assert added == 1 and model is not None
    assert len(trained) == 1
    assert synchronize(snapshot, [first, duplicate], tokens, train) == (0, None, None)
    second = {"sentence": "nufi yī", "path": "Scans", "reference": "Scan 009"}
    assert synchronize(snapshot, [second], tokens, train) == (0, None, None)
    rows = [json.loads(line) for line in snapshot.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 2 and len(rows[-1]["sources"]) == 3
    assert len(trained) == 1


def test_requested_muntoho_tone_applies_to_this_phrase():
    assert clean_text("Tɑ’ nǎm ghʉ̌ mbhʉ́ mʉ̄ntohō.") == "tɑ' nǎm ghʉ̌ mbhʉ̄ mʉ̄ntohō"
    assert clean_text("mbhʉ́ mʉ̄ntohō") == "mbhʉ́ mʉ̄ntohō"
