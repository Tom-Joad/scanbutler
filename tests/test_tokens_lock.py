from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path

from scanbutler import tokens as tokens_module
from scanbutler.tokens import TokenStore


def test_two_stores_adding_at_once_keep_both_tokens(tmp_path, monkeypatch):
    # Two `docker exec ... token add` at the same time: each shows its token,
    # so neither may be lost by the other's write.
    path = tmp_path / "api" / "tokens.json"
    first, second = TokenStore(path), TokenStore(path)
    real = tokens_module.write_private
    other = {}

    def slow_write(target, text):
        if "thread" not in other:  # the first writer: let the second one try meanwhile
            other["thread"] = threading.Thread(target=lambda: other.setdefault("token", second.add("b")))
            other["thread"].start()
            other["thread"].join(0.5)  # without the file lock it would finish here
        real(target, text)

    monkeypatch.setattr(tokens_module, "write_private", slow_write)
    token_a = first.add("a")
    other["thread"].join(5)

    service = TokenStore(path)  # what the running API reads
    assert service.check(token_a) == "a"
    assert service.check(other["token"]) == "b"
    assert first.check(other["token"]) == "b"  # and a store that wrote before sees the change


def test_remove_rereads_what_another_store_added(tmp_path):
    path = tmp_path / "tokens.json"
    first, second = TokenStore(path), TokenStore(path)
    first.add("a")
    first.tokens()  # cached
    token_b = second.add("b")
    first.remove("a")
    assert [t.name for t in TokenStore(path).tokens()] == ["b"]
    assert first.check(token_b) == "b"


def test_two_processes_adding_at_once_keep_every_token(tmp_path):
    path = tmp_path / "tokens.json"
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from scanbutler.tokens import TokenStore\n"
        "store = TokenStore(Path(sys.argv[1]))\n"
        "for n in range(15):\n"
        "    store.add(f'{sys.argv[2]}-{n}')\n"
    )
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    runs = [subprocess.Popen([sys.executable, "-c", script, str(path), who], env=env) for who in ("a", "b")]
    assert [run.wait(60) for run in runs] == [0, 0]
    assert len(TokenStore(path).tokens()) == 30
