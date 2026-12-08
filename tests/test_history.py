"""Every account directory shares one conversation store with the default directory."""

import io
import json
import os
import time

from antigravity_swap import agy, paths, supervise
from antigravity_swap.store import Registry

from test_core import add_accounts


def put(path, text, age=0.0):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    t = time.time() - age
    os.utime(path, (t, t))


def test_session_history_merges_into_the_shared_store(env):
    add_accounts(env, "a@x.io", "b@x.io")
    shared = paths.cli_dir(env.gdir)
    own = paths.cli_dir(paths.session_dir(1))
    put(shared / "conversations" / "x.db", "x default", age=600)
    put(shared / "conversations" / "x.db-wal", "x default wal", age=600)
    put(own / "conversations" / "x.db", "x continued after a hop", age=10)   # newer: wins as a set
    put(own / "conversations" / "y.db", "y only here", age=10)
    put(shared / "conversations" / "z.db", "z default", age=10)
    put(own / "conversations" / "z.db", "z stale copy", age=600)             # older: dropped
    put(own / "brain" / "x" / "plan.md", "plan v2", age=10)
    put(shared / "brain" / "x" / "plan.md", "plan v1", age=600)
    put(shared / "brain" / "x" / "notes.md", "notes", age=600)

    live = (own / "conversations" / "x.db").stat().st_ino  # a running session has x open

    agy.prepare_session(Registry.load().get(1), default_gdir=env.gdir)

    for name in ("conversations", "brain"):
        assert (own / name).is_symlink() and (own / name).resolve() == (shared / name).resolve()
    conv = shared / "conversations"
    assert (conv / "x.db").read_text() == "x continued after a hop"
    assert (own / "conversations" / "x.db").stat().st_ino == live  # its path still names its file
    assert not (conv / "x.db-wal").exists()  # the losing copy's log is not paired with the winner
    assert (conv / "y.db").read_text() == "y only here"
    assert (conv / "z.db").read_text() == "z default"
    assert (shared / "brain" / "x" / "plan.md").read_text() == "plan v2"
    assert (shared / "brain" / "x" / "notes.md").read_text() == "notes"
    assert not any(p.name.startswith(".") for p in own.iterdir())  # nothing left aside


def test_continue_picks_the_latest_conversation_across_accounts(env, monkeypatch, tmp_path, capfd):
    env.plan({"a@x.io": "ok", "b@x.io": "ok"})
    add_accounts(env, "a@x.io", "b@x.io")
    work = tmp_path / "proj"
    work.mkdir()
    monkeypatch.chdir(work)
    shared = paths.cli_dir(env.gdir)
    put(shared / "conversations" / "older.db", "turn by a@x.io\n", age=600)
    put(shared / "conversations" / "newer.db", "turn by b@x.io\n", age=10)
    put(shared / "cache" / "last_conversations.json", json.dumps({str(work): "older"}))
    put(paths.cli_dir(paths.session_dir(2)) / "cache" / "last_conversations.json", json.dumps({str(work): "newer"}))

    err = io.StringIO()
    rc = supervise.run_interactive(env.manager(), ["-c"], target="1", err=err, grace=0)
    assert rc == 0, err.getvalue()
    args = env.calls()[0]["args"]
    assert "-c" not in args and args[args.index("--conversation") + 1] == "newer"
    assert "conv=newer turns=2" in capfd.readouterr().out
