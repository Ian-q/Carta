"""Provenance rules of #137: every derived statement cites its transcript and turns,
and a claimed outcome must quote the transcript. Plus the headline, worktree and
issue-reference fixes found on the first real backfill. All text is invented."""
import json
import subprocess
import sys
from unittest.mock import patch

import pytest
import yaml
from qdrant_client import QdrantClient

from carta.sessions import brief as br
from carta.sessions import index as sidx
from carta.sessions import provenance as prov
from carta.sessions import recall as rc
from carta.sessions.project import transcript_slug
from carta.sessions.record import build_record, headline_prompt
from carta.sessions.tests.corpus import bow_embedding, make_cfg, utc_tz
from carta.sessions.tests.synth import Transcript, standard_session
from carta.sessions.transcript import read_transcript


@pytest.fixture
def env(tmp_path, monkeypatch):
    with utc_tz(monkeypatch):
        root = tmp_path / "widgets"
        root.mkdir()
        cfg = make_cfg(root, tmp_path)
        yield {"root": root, "cfg": cfg, "tmp": tmp_path}


def _write(env, tr: Transcript):
    d = env["tmp"] / "projects" / transcript_slug(tr.cwd)
    return tr.write(d / f"{tr.session_id}.jsonl")


def _index(env, transcripts, **kw):
    client = env.get("client") or QdrantClient(":memory:")
    for tr in transcripts:
        _write(env, tr)
    with patch("carta.embed.embed.get_embedding", side_effect=bow_embedding):
        s = sidx.run_index(env["cfg"], env["root"], client=client, backfill=True,
                           force=True, verbose=False, **kw)
    env["client"] = client
    return s


def _points(env):
    pts, _ = env["client"].scroll(sidx.sessions_collection(env["cfg"]), limit=1000,
                                  with_payload=True)
    return pts


# ---------------------------------------------------------------------------
# Rule 2: the quote check
# ---------------------------------------------------------------------------

TEXTS = ["Please make the counter thread-safe",
         "I wrapped bump() in a lock.\n\nThe  tests   pass now.",
         "Opened PR #57 for review."]


def test_quote_with_different_whitespace_matches():
    assert prov.check_quote("The tests\n pass\tnow", TEXTS, 1, 1) is None
    assert prov.check_quote("  wrapped bump() in a lock. The tests ", TEXTS, 1, 1) is None


def test_quote_may_span_its_cited_turns():
    assert prov.check_quote("tests pass now. Opened PR #57", TEXTS, 1, 2) is None


def test_fabricated_quote_is_flagged():
    assert prov.check_quote("I rewrote the whole scheduler", TEXTS, 0, 2) == "quote_not_found"


def test_quote_from_the_wrong_turn_is_flagged():
    assert prov.check_quote("Opened PR #57 for review", TEXTS, 1, 1) == "quote_not_found"


@pytest.mark.parametrize("quote,start,end,reason", [
    ("", 1, 1, "no_quote"),
    ("lock", 1, 1, "quote_too_short"),
    ("wrapped bump() in a lock", None, None, "no_turns"),
    ("wrapped bump() in a lock", 2, 1, "bad_turn_range"),
    ("wrapped bump() in a lock", 1, 9, "bad_turn_range"),
])
def test_quote_check_reasons(quote, start, end, reason):
    assert prov.check_quote(quote, TEXTS, start, end) == reason


def test_a_model_cannot_cite_the_whole_session():
    texts = ["filler text here"] * 30
    assert prov.check_quote("filler text here", texts, 0, 29) == "turn_range_too_wide"


def test_outcomes_from_model_shapes():
    assert prov.outcomes_from_model(None) == []
    [bare] = prov.outcomes_from_model("Did a thing.")
    assert bare["quote"] == "" and bare["status"] == prov.UNVERIFIED
    [o] = prov.outcomes_from_model({"text": "Fixed it", "quote": "q", "turn": 3})
    assert (o["kind"], o["turn_start"], o["turn_end"], o["source"]) == \
        ("summary", 3, 3, "model")
    many = prov.outcomes_from_model([{"kind": "fixed", "text": "a", "quote": "b",
                                      "turn_start": 1, "turn_end": 2}, "c", 7])
    assert [m["kind"] for m in many] == ["fixed", "summary"]


def test_unverified_count_and_share_appear_in_index_json(env, monkeypatch, capsys):
    root = env["root"]
    (root / ".carta").mkdir()
    (root / ".carta" / "config.yaml").write_text(yaml.safe_dump({
        "project_name": "widgets", "qdrant_url": "http://unused.invalid:6333",
        "sessions": env["cfg"]["sessions"], "embed": {"embedding_workers": 1}}))
    _write(env, standard_session(str(root)))
    monkeypatch.chdir(root)

    def fabricated(rec):
        return {"text": "Rewrote the scheduler.", "quote": "rewrote the scheduler from "
                "scratch", "turn": 17}

    real_run = sidx.run_index
    monkeypatch.setattr(sidx, "run_index",
                        lambda *a, **k: real_run(*a, summarize=fabricated, **k))
    monkeypatch.setattr(sys, "argv", ["carta", "sessions", "index", "--backfill",
                                      "--dry-run", "--json"])
    from carta import cli
    cli.main()
    out = json.loads(capsys.readouterr().out)
    counts = out["outcomes"]
    assert counts["by_source"]["model"] == {"total": 1, "verified": 0, "unverified": 1,
                                            "unverified_share": 1.0}
    # The builder's own copies (final message, commit) all verify.
    assert counts["by_source"]["rule"]["unverified"] == 0
    assert counts["by_source"]["rule"]["total"] == 2
    assert counts["unverified"] == 1
    assert out["records"][0]["unverified_outcomes"] == 1


def test_unverified_summary_is_stored_marked_and_kept_out_of_brief(env):
    _index(env, [standard_session(str(env["root"]))],
           summarize=lambda rec: {"text": "Rewrote the scheduler.",
                                  "quote": "Done: the counter is locked", "turn": 2})
    rec = next(p.payload for p in _points(env) if p.payload["chunk_index"] == 0)["record"]
    assert rec["summary"] == "Rewrote the scheduler."
    so = prov.summary_outcome(rec)
    assert so["status"] == prov.UNVERIFIED and so["reason"] == "quote_not_found"

    lines = br.build_brief(env["cfg"], env["root"], repo_root=env["root"],
                           client=env["client"])
    assert not any("Rewrote" in ln for ln in lines)

    with patch("carta.embed.embed.get_embedding", side_effect=bow_embedding):
        hits = rc.recall("widget counter thread-safe", env["cfg"], client=env["client"])
    assert hits[0]["summary_status"] == prov.UNVERIFIED
    assert "summary (UNVERIFIED" in rc.format_results(hits)


def test_verified_summary_cites_its_turn(env):
    s = _index(env, [standard_session(str(env["root"]))],
               summarize=lambda rec: {"text": "Locked the counter and opened a PR.",
                                      "quote": "the counter is locked and PR #57 is open",
                                      "turn": 17})
    assert s["outcomes"]["by_source"]["model"]["verified"] == 1
    lines = br.build_brief(env["cfg"], env["root"], repo_root=env["root"],
                           client=env["client"])
    assert "Locked the counter and opened a PR." in lines[2]
    assert lines[2].endswith("[sess-alp t17]")


# ---------------------------------------------------------------------------
# Rule 1: citations
# ---------------------------------------------------------------------------

def test_record_cites_the_turn_of_every_copied_item(env):
    tf = read_transcript(_write(env, standard_session(str(env["root"]))))
    rec = build_record(tf, repo_root=env["root"])
    texts = prov.turn_texts(tf)
    assert rec.turn_count == len(texts) == 18
    assert len(rec.prompt_turns) == len(rec.prompts)
    for p, t in zip(rec.prompts, rec.prompt_turns):
        if not p.startswith("/"):             # a slash command is rendered, not copied
            assert prov.normalize_ws(p) in prov.normalize_ws(texts[t])
    for f, t in zip(rec.files_edited, rec.file_turns):
        assert f.split("/")[-1] in texts[t]
    assert rec.commit_turns == [11]
    assert "the counter is locked" in texts[rec.final_turn]
    assert all(o["status"] == prov.VERIFIED and o["source"] == "rule" for o in rec.outcomes)


def test_every_chunk_carries_a_turn_range(env):
    env["cfg"]["embed"]["chunking"] = {"max_tokens": 40, "overlap_fraction": 0.1,
                                       "contextual_header": True}
    tr = Transcript("sess-long", str(env["root"]))
    for i in range(12):
        tr.prompt(f"Step {i}: adjust the gearbox ratio table entry number {i} again")
        tr.say(f"Adjusted entry {i}.")
    _index(env, [tr])
    pts = _points(env)
    assert len(pts) > 2
    spans = [(p.payload["turn_start"], p.payload["turn_end"]) for p in pts]
    assert all(isinstance(a, int) and isinstance(b, int) and a <= b for a, b in spans)
    # A chunk from the middle of the prompt list cites part of the session, not all.
    assert any((a, b) != (0, 23) for a, b in spans)


def test_recall_prints_a_citation_with_every_hit_and_passage(env):
    _index(env, [standard_session(str(env["root"]))])
    with patch("carta.embed.embed.get_embedding", side_effect=bow_embedding):
        [hit] = rc.recall("widget counter thread-safe", env["cfg"], client=env["client"])
    c = hit["citation"]
    assert c["session_id"] == "sess-alpha" and c["transcript_path"].endswith(
        "sess-alpha.jsonl")
    assert isinstance(c["turn_start"], int) and isinstance(c["turn_end"], int)
    assert c["resolves_to"] == "transcript"
    assert all(isinstance(p["turn_start"], int) for p in hit["passages"])
    text = rc.format_results([hit])
    assert "cite: " + c["transcript_path"] in text and "  [t" in text


def test_citation_of_a_pruned_transcript_says_so(env):
    path = _write(env, standard_session(str(env["root"])))
    _index(env, [])
    path.unlink()
    with patch("carta.embed.embed.get_embedding", side_effect=bow_embedding):
        [hit] = rc.recall("widget counter", env["cfg"], client=env["client"])
    assert hit["citation"]["resolves_to"] == "record"
    assert "transcript pruned" in rc.format_results([hit])


def test_derived_layer_write_failure_leaves_the_record_searchable(env):
    def boom(*a, **k):
        raise RuntimeError("checker crashed")

    with patch.object(prov, "verify", side_effect=boom):
        s = _index(env, [standard_session(str(env["root"]))],
                   summarize=lambda rec: {"text": "x" * 20, "quote": "y" * 20, "turn": 1})
    assert s["indexed"] == 1
    rec = next(p.payload for p in _points(env) if p.payload["chunk_index"] == 0)["record"]
    assert rec["prompts"] and rec["summary"] is None and rec["outcomes"] == []
    with patch("carta.embed.embed.get_embedding", side_effect=bow_embedding):
        hits = rc.recall("widget counter thread-safe", env["cfg"], client=env["client"])
    assert hits and hits[0]["session_id"] == "sess-alpha"


def test_recall_falls_back_when_derived_fields_are_missing_or_malformed(env):
    _index(env, [standard_session(str(env["root"]))])
    coll = sidx.sessions_collection(env["cfg"])
    for p in _points(env):
        pl = dict(p.payload)
        pl.pop("turn_start"), pl.pop("turn_end")
        if pl["chunk_index"] == 0:
            pl["record"] = {**pl["record"], "outcomes": "garbage", "turn_count": None,
                            "summary": "old summary"}
        env["client"].overwrite_payload(coll, payload=pl, points=[p.id])
    with patch("carta.embed.embed.get_embedding", side_effect=bow_embedding):
        [hit] = rc.recall("widget counter thread-safe", env["cfg"], client=env["client"])
    assert hit["citation"]["turn_start"] is None
    assert hit["summary_status"] == prov.UNVERIFIED
    assert "turn range unknown" in rc.format_results([hit])
    lines = br.build_brief(env["cfg"], env["root"], repo_root=env["root"],
                           client=env["client"])
    assert "old summary" not in "\n".join(lines) and "[sess-alp" in lines[2]


# ---------------------------------------------------------------------------
# Headline: slash commands and boilerplate are not what the session was about
# ---------------------------------------------------------------------------

def test_headline_skips_commands_and_boilerplate():
    assert headline_prompt(["/model", "/clear", "/review carefully",
                            "This session is being continued from a previous conversation "
                            "that ran out of context.",
                            "Tidy the gearbox table", "later"]) == "Tidy the gearbox table"
    assert headline_prompt(["/model", "/compact keep the API notes"]) == ""
    assert headline_prompt(["/Users/someone/path is not a command"]) == \
        "/Users/someone/path is not a command"


def test_brief_line_uses_the_first_typed_prompt(env):
    tr = Transcript("sess-cmds", str(env["root"]))
    tr.slash("/model", "opus")
    tr.slash("/clear")
    tr.prompt("This session is being continued from a previous conversation. Summary: ...")
    tr.prompt("Rename the sprocket module")
    tr.say("Renamed.")
    _index(env, [tr])
    lines = br.build_brief(env["cfg"], env["root"], repo_root=env["root"],
                           client=env["client"])
    assert "Rename the sprocket module" in lines[2] and "/model" not in lines[2]


def test_commands_only_session_falls_back_to_its_custom_title(env):
    tr = Transcript("sess-only-cmds", str(env["root"]))
    tr.slash("/model", "opus")
    tr.say("Model set.")
    tr.title("Sprocket naming", kind="custom-title")
    bare = Transcript("sess-bare", str(env["root"]), start_minutes=-60)
    bare.slash("/clear")
    _index(env, [tr, bare])
    lines = br.build_brief(env["cfg"], env["root"], repo_root=env["root"],
                           client=env["client"])
    assert "Sprocket naming" in lines[2] and "/model" not in lines[2]
    assert "(no typed prompt)" in lines[3] and "/clear" not in lines[3]


# ---------------------------------------------------------------------------
# Worktrees: names do not depend on which checkout found the config
# ---------------------------------------------------------------------------

def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, timeout=120)


@pytest.fixture
def repo(env):
    root = env["root"]
    _git("init", "-q", "-b", "main", cwd=root)
    _git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
         "--allow-empty", "-m", "init", cwd=root)
    _git("worktree", "add", "-q", ".worktrees/gears", "-b", "gears", cwd=root)
    return root


def test_index_from_a_linked_worktree_names_repo_and_worktree_correctly(env, repo):
    wt = repo / ".worktrees" / "gears"
    _write(env, Transcript("sess-main", str(repo)).prompt("Main checkout work"))
    _write(env, Transcript("sess-wt", str(wt), start_minutes=60).prompt("Worktree work"))
    client = QdrantClient(":memory:")
    with patch("carta.embed.embed.get_embedding", side_effect=bow_embedding):
        # As the Stop hook does from inside the worktree: config found there.
        sidx.run_index(env["cfg"], wt, client=client, backfill=True, verbose=False)
    env["client"] = client
    heads = {p.payload["session_id"]: (p.payload["repo"], p.payload["worktree"])
             for p in _points(env)}
    assert heads == {"sess-main": ("widgets", "widgets"), "sess-wt": ("widgets", "gears")}


def test_brief_from_a_linked_worktree_labels_sections_correctly(env, repo):
    wt = repo / ".worktrees" / "gears"
    _index(env, [Transcript("sess-main", str(repo)).prompt("Main checkout work")])
    lines = br.build_brief(env["cfg"], wt, repo_root=wt, client=env["client"])
    # No session ran in this worktree yet, so its section is omitted.
    assert lines[1] == "Recent in widgets:"
    assert lines[2].startswith("  ") and "[widgets] Main checkout work" in lines[2]
    assert not any("This worktree" in ln for ln in lines)

    _index(env, [Transcript("sess-wt", str(wt), start_minutes=60).prompt("Worktree work")])
    lines = br.build_brief(env["cfg"], wt, repo_root=wt, client=env["client"])
    assert lines[1] == "This worktree gears:" and "Worktree work" in lines[2]
    assert lines[3] == "Elsewhere in widgets:" and "[widgets] Main checkout work" in lines[4]


# ---------------------------------------------------------------------------
# Issue references
# ---------------------------------------------------------------------------

def test_attachment_markers_and_list_numbers_are_not_issue_refs(env):
    tr = Transcript("sess-refs", str(env["root"]))
    tr.prompt("[Image #1] [Image #2] the gauge looks wrong, compare with [Pasted text #5 "
              "+12 lines] and see #314")
    tr.say("Three causes: #1 the scale, #2 the offset, #6 the rounding.")
    tr.tool("Bash", {"command": "git commit -m 'Fix gauge scale\n\nRefs #271'"}, "c1")
    tr.tool_result("c1", "[main 1a2b3c4] Fix gauge scale")
    tr.tool("Bash", {"command": "gh issue view 99"}, "c2")
    tr.tool_result("c2", "title: gauge #7 #8")
    tr.say("Done, PR #400 is open.")
    rec = build_record(read_transcript(_write(env, tr)), repo_root=env["root"])
    assert rec.issues == [99, 271, 314]
    assert rec.prs == [400]
