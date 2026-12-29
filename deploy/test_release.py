"""只模擬外部指令，測試不碰分支、tag、Actions 或正式機。"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import release as r

TAG = "v2.3.4"
REF = f"refs/tags/{TAG}"
CHECK = {"name": "selftest", "workflowName": "selftest", "conclusion": "SUCCESS"}


@pytest.fixture
def scenario(monkeypatch):
    pr = dict(number=42, title=f"Release {TAG}", state="OPEN", headRefOid="dev", baseRefOid="base",
              baseRefName="main", isDraft=False, isCrossRepository=False, mergeable="MERGEABLE",
              statusCheckRollup=[CHECK], mergeCommit={"oid": "merged"})
    revs = {"origin/develop": "dev", "origin/main": "base", "base^{tree}": "old",
            "dev^{tree}": "new", "merged^{tree}": "new", REF + "^{}": "merged"}
    workflow = dict(id=7, head_branch=TAG, head_sha="merged", status="completed", conclusion="success", html_url="url")
    state = dict(pr=pr, prs=[], remote="", local="", revs=revs, workflow=workflow, writes=[], ssh=[],
                 jobs=["image (web)", "image (worker)", "deploy / deploy"], runner="online", health="healthy")

    def api(path, *args):
        if path == "actions/runners":
            return {"runners": [{"status": state["runner"], "labels": [{"name": n} for n in
                                  ("self-hosted", "Linux", "X64", "docker")]}]}
        if path == "pulls":
            state["writes"].append("open")
            state["prs"].append(pr)
            return pr
        if path == "pulls/42/merge":
            assert "sha=dev" in args and "merge_method=merge" in args
            state["writes"].append("merge")
            pr["state"] = "MERGED"
            revs["origin/main"] = "merged"
            return {"merged": True, "sha": "merged"}
        return {
            "actions/runs/7/jobs": {"jobs": [{"name": n, "conclusion": "success"} for n in state["jobs"]]},
            "actions/workflows/release.yml/runs?event=push&head_sha=merged": {"workflow_runs": [workflow]},
        }[path]

    def run(*args):
        if args[:2] == ("git", "rev-parse"):
            return revs[args[2]]
        if args[:3] == ("git", "tag", "-a"):
            assert args[3:5] == (TAG, "merged")
            state["writes"].append("tag")
            state["local"] = TAG
        elif args == ("git", "push", "origin", REF):
            state["writes"].append("push")
            state["remote"] = f"object {REF}\nmerged {REF}^{{}}"
        elif args[0] == "/usr/bin/ssh":
            name = args[-1].split()[-1]
            assert args[1] == "test-host" and " inspect " in args[-1]
            state["ssh"].append(name)
            service = name.split("-")[-2]
            return f"ghcr.io/ponywen0819/newsletter-ops-{service}:{TAG} running {state['health']}"
        else:
            return {
                ("gh", "pr", "list"): json.dumps(state["prs"]),
                ("gh", "pr", "view"): json.dumps(pr),
                ("git", "fetch", "--no-tags"): "",
                ("git", "ls-remote", "origin"): state["remote"],
                ("git", "merge-tree", "--write-tree"): "new",
                ("git", "tag", "--list"): state["local"],
                ("git", "cat-file", "-t"): "tag",
            }[args[:3]]

    monkeypatch.setattr(r, "run", run)
    monkeypatch.setattr(r, "api", api)
    monkeypatch.setattr(r, "load_env", lambda: {"NEWSLETTER_PROD_SSH": "test-host"})
    monkeypatch.setattr(r.time, "sleep", lambda _: pytest.fail("意外等待"))
    return state


def test_release_and_resume(scenario):
    r.release(TAG)
    r.release(TAG)
    assert scenario["writes"] == ["open", "merge", "tag", "push"]
    assert scenario["ssh"] == ["newsletter-ops-web-1", "newsletter-ops-worker-1"] * 2
    scenario["remote"] = f"other {REF}^{{}}"
    with pytest.raises(r.DevError, match="遠端"):
        r.release(TAG)


def test_resume_after_merge_and_local_tag(scenario):
    scenario["revs"]["merged^{tree}"] = "different"
    with pytest.raises(r.DevError, match="合併內容"):
        r.release(TAG)
    assert scenario["writes"] == ["open", "merge"]
    scenario["revs"]["merged^{tree}"] = "new"
    scenario["local"] = TAG
    r.release(TAG)
    assert scenario["writes"] == ["open", "merge", "push"]


def test_preflight(scenario):
    with pytest.raises(r.DevError, match="用法"):
        r.release("v1.2")
    scenario["runner"] = "offline"
    with pytest.raises(r.DevError, match="runner"):
        r.release(TAG)
    scenario.update(runner="online", remote=f"old {REF}")
    with pytest.raises(r.DevError, match="已存在"):
        r.release(TAG)
    assert not scenario["writes"]


def test_checks(scenario):
    pr = scenario["pr"]
    pr["statusCheckRollup"] = []
    assert not r.ready(42, "dev", "base")
    pr["statusCheckRollup"] = [dict(CHECK, conclusion="SKIPPED")]
    with pytest.raises(r.DevError, match="SKIPPED"):
        r.release(TAG)
    pr.update(statusCheckRollup=[CHECK], headRefOid="moved")
    with pytest.raises(r.DevError, match="變動"):
        r.release(TAG)
    assert scenario["writes"] == ["open"]


def test_deployment(scenario):
    assert not r.deployed("v1.0.0", "merged")
    scenario["workflow"]["conclusion"] = "failure"
    with pytest.raises(r.DevError, match="failure"):
        r.release(TAG)
    scenario["workflow"]["conclusion"] = "success"
    scenario["jobs"].pop()
    with pytest.raises(r.DevError, match="未完成"):
        r.release(TAG)
    assert not scenario["ssh"]
    scenario["jobs"].append("deploy / deploy")
    scenario["health"] = "unhealthy"
    with pytest.raises(r.DevError, match="unhealthy"):
        r.release(TAG)
