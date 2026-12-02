import json
import shutil
import sys
import subprocess
from contextlib import closing
from dataclasses import replace

import pytest

from agent_flywheel import config, drafting, evals, repair_memory, store
from test_drafting import fly_for


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          text=True, capture_output=True).stdout.strip()


@pytest.mark.parametrize("name", ["Repair-Memory.toml", "repair-evidence/review with spaces.txt", "suites.toml"])
def test_fix_cannot_write_human_review_inputs(tmp_path, name):
    git(tmp_path, "init")
    path = tmp_path / "specs/agent-evals" / name
    path.parent.mkdir(parents=True)
    path.write_text("drafted content\n")
    rel = path.relative_to(tmp_path).as_posix()
    assert drafting.preflight_fix(
        worktree=tmp_path, evals_rel="specs/agent-evals", case_id="repair",
        result={"outcome": "patch", "fix_paths": [rel]},
    ) == f"fix must not edit human-reviewed evaluation inputs: {rel}"


@pytest.mark.parametrize("evals_rel", [".", "specs/agent-evals"])
def test_catalog_requires_exact_tracked_review_artifacts(tmp_path, evals_rel):
    git(tmp_path, "init")
    root = tmp_path / evals_rel
    evidence = root / "repair-evidence/public/replay.txt"
    evidence.parent.mkdir(parents=True)
    evidence.write_text("Reviewed replay\n")
    (root / "suites.toml").write_text("[holdout]\ncases = []\n")
    catalog = (
        '[[examples]]\nid = "valid"\nattempt_id = "prior"\ntarget_case = "repair"\n'
        'evidence_case = "public"\nevidence = "repair-evidence/public/replay.txt"\n'
        'input = "Short heading"\nexpected = "Report the heading"\n'
    )
    alias = root / "Repair-Memory.toml"
    alias.write_text(catalog)
    git(tmp_path, "add", ".")
    git(tmp_path, "-c", "user.name=Flywheel tests", "-c", "user.email=flywheel@example.test", "commit", "-m", "seed")
    assert repair_memory.load_catalog(tmp_path, evals_rel) == (set(), [])

    canonical = root / "repair-memory.toml"
    git(tmp_path, "mv", str(alias), str(canonical))
    canonical.write_text(catalog + catalog.replace('"valid"', '"missing"').replace("replay.txt", "missing.txt"))
    (evidence.parent / "missing.txt").write_text("Untracked, not reviewed\n")
    git(tmp_path, "add", str(canonical))
    git(tmp_path, "-c", "user.name=Flywheel tests", "-c", "user.email=flywheel@example.test", "commit", "-m", "review")
    _, examples = repair_memory.load_catalog(tmp_path, evals_rel)
    assert [entry["id"] for entry in examples] == ["valid"]


@pytest.mark.skipif(shutil.which("sandbox-exec") is None, reason="autonomous structural evaluation needs sandbox-exec")
def test_reviewed_memory_from_rejected_repair(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "--bare", "-b", "main")
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Flywheel tests")
    git(repo, "config", "user.email", "flywheel@example.test")
    git(repo, "remote", "add", "origin", str(origin))
    evals_rel = "specs/evals[prod]"
    root = repo / evals_rel
    holdout = root / "cases/private-check"
    holdout.mkdir(parents=True)
    (holdout / "case.toml").write_text('id = "private-check"\nkind = "structural"\ncomponent = "rules"\nseverity = "high"\n')
    (holdout / "fixture.txt").write_text("holdout must not appear")
    (root / "suites.toml").write_text('[all]\n[holdout]\ncases = ["private-check"]\n')
    broken_check = root / "cases/check-error"
    broken_check.mkdir()
    (broken_check / "case.toml").write_text(
        'id = "check-error"\nkind = "structural"\ncomponent = "rules"\nseverity = "high"\n'
        '[structural]\ncommand = "/missing-flywheel-check"\n'
    )
    (repo / "rule.txt").write_text("broken\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "seed")
    git(repo, "push", "origin", "main")

    case = f"{evals_rel}/cases/repair"
    case_files = {
        "case.toml": 'id = "repair"\nkind = "structural"\ncomponent = "rules"\nseverity = "high"\n'
                     '[structural]\ncommand = "/usr/bin/grep -qx repaired rule.txt"\n',
        "negative/rule.txt": "broken\n",
    }
    prompts = []

    class Runner:
        def draft_argv(self, prompt_path, *, cwd, **_kwargs):
            label = prompt_path.stem
            prompt = prompt_path.read_text()
            prompts.append((label, prompt))
            assert not (cwd / evals_rel / "cases/private-check/fixture.txt").exists()
            assert not (cwd / evals_rel / "repair-evidence").exists()
            assert not (cwd / evals_rel / "repair-memory.toml").exists()
            if label == "prompt-verifier":
                files = {f"{case}/{name}": text for name, text in case_files.items()}
                response = dict(outcome="case", case_kind="structural", case_paths=list(files))
            else:
                assert (cwd / case / "case.toml").is_file()
                files = {"rule.txt": "repaired\n" if "Report the heading" in prompt else "still broken\n"}
                response = dict(outcome="patch", fix_paths=list(files), prediction="The rule will catch short headings.")
            script = (
                "from pathlib import Path\n"
                f"root = Path({str(cwd)!r})\n"
                f"for file, text in {files!r}.items():\n"
                "    path = root / file\n"
                "    path.parent.mkdir(parents=True, exist_ok=True)\n"
                "    path.write_text(text)\n"
                f"print({json.dumps(response)!r})\n"
            )
            return [sys.executable, "-c", script]

    state = tmp_path / "state"
    monkeypatch.setattr(drafting, "DEFAULT_STATE", state)
    home = tmp_path / "config"
    home.mkdir()
    monkeypatch.setenv("AGENT_FLYWHEEL_HOME", str(home))
    (home / "flywheel.toml").write_text('[repair_memory]\nenabled = true\n')
    fly = replace(fly_for(root), runner=Runner(), repair_memory=config.build(repo=str(repo)).repair_memory)
    db = tmp_path / "db/state.sqlite"
    compare = evals.compare

    def observe(*args, **kwargs):
        with closing(store.connect_readonly(db)) as reader:
            row = store.attempts(reader, status="running")[0]
            memory = json.loads(row["result_json"])["repair_memory"]
            assert memory["prediction"] == "The rule will catch short headings."
            assert "observations" not in memory
        return compare(*args, **kwargs)

    monkeypatch.setattr(evals, "compare", observe)
    with closing(store.connect(db)) as conn:
        store.promote_case(
            conn, signal_ids=[], fingerprint="heading-rule", component="rules",
            severity="high", diagnosis="Short headings are missed", case_id="repair",
        )
        first = drafting.run_attempt(fly, conn, case_id="repair")
        assert first["status"] == "needs_revision", first
        source = first["attempt_id"]
        previous = json.loads(store.attempts(conn, case_id="repair")[0]["result_json"])["repair_memory"]
        assert previous["observations"] == [{"id": "repair", "kind": "structural", "verdict": "same-fail"}]
        assert "still broken" in (state / previous["patch"]).read_text()
        assert not store.case_eval_runs(conn, "private-check")
        assert store.cases(conn, status="candidate")[0]["id"] == "repair"

        for case_id in ("repair", "private-check"):
            evidence = root / "repair-evidence" / case_id / "replay.txt"
            evidence.parent.mkdir(parents=True)
            evidence.write_text("Reviewed replay of the heading rule\n")
        (root / "repair-memory.toml").write_text(
            f'[[examples]]\nid = "short-heading"\nattempt_id = "{source}"\ntarget_case = "repair"\n'
            'evidence_case = "repair"\nevidence = "repair-evidence/repair/replay.txt"\n'
            'input = "Short heading"\nexpected = "Report the heading"\n'
            f'[[examples]]\nid = "private-example"\nattempt_id = "{source}"\ntarget_case = "repair"\n'
            'evidence_case = "private-check"\nevidence = "repair-evidence/private-check/replay.txt"\n'
            'input = "hidden sentinel"\nexpected = "Do not export this"\n'
        )
        git(repo, "add", ".")
        git(repo, "commit", "-m", "review examples")
        git(repo, "push", "origin", "main")
        second = drafting.run_attempt(fly, conn, case_id="repair")
        assert second["status"] == "fixed", second
        assert "Report the heading" not in prompts[2][1]
        assert "Report the heading" in prompts[3][1]
        assert "hidden sentinel" not in prompts[3][1]
        assert source in prompts[3][1]
        current = next(r for r in store.attempts(conn) if r["id"] == second["attempt_id"])
        assert json.loads(current["result_json"])["repair_memory"]["examples"] == ["short-heading"]
        assert git(origin, "rev-parse", "main") == second["head_sha"]
        assert store.cases(conn, status="active")[0]["id"] == "repair"


def test_reviewed_examples_wait_for_attempt_completion(tmp_path):
    db = tmp_path / "db/state.sqlite"
    with closing(store.connect(db)) as writer, closing(store.connect_readonly(db)) as reader:
        case_id = store.promote_case(
            writer, signal_ids=[], fingerprint="heading-rule", component="rules",
            severity="high", diagnosis="Short headings are missed",
        )
        catalog = []

        def lease(attempt_name):
            attempt, _ = store.lease_candidate(
                writer, case_id=case_id, model="test", prompt_version="v1", base_sha="base",
                branch_name=attempt_name, worktree_path=str(tmp_path),
            )
            catalog.append(dict(attempt_id=attempt, target_case=case_id, evidence_case=case_id))
            return attempt

        def read_examples():
            return repair_memory.select_examples(
                reader, repo=tmp_path, case_id=case_id, holdout=set(), catalog=catalog,
            )

        record = {"repo": str(tmp_path), "prediction": "The heading will be reported."}
        interrupted = lease("interrupted")
        store.save_running_attempt_result(writer, interrupted, head_sha="head",
                                          result_json=json.dumps({"repair_memory": record}))
        assert read_examples() == []

        record["observations"] = [{"id": case_id, "kind": "structural", "verdict": "same-fail"}]
        payload = json.dumps({"repair_memory": record})
        store.save_running_attempt_result(writer, interrupted, head_sha="head", result_json=payload)
        assert read_examples() == []
        store.recover_running_attempts(writer)
        with pytest.raises(RuntimeError, match="inactive draft attempt"):
            store.save_running_attempt_result(writer, interrupted, head_sha="head", result_json=payload)
        assert read_examples() == []

        completed = lease("completed")
        store.save_running_attempt_result(writer, completed, head_sha="head", result_json=payload)
        store.complete_attempt(writer, completed, status="needs_revision", head_sha="head", result_json=payload)
        assert [entry["attempt_id"] for entry in read_examples()] == [completed]
