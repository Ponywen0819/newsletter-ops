"""npm run release -- vX.Y.Z。以 GitHub 上的 PR、tag 與 Actions 紀錄續跑。"""
import json
import re
import shlex
import subprocess
import sys
import time

from devtools import DevError, load_env, target


def run(*args):
    return subprocess.check_output(args, text=True, timeout=120).strip()


def api(path, *args):
    return json.loads(run("gh", "api", "repos/{owner}/{repo}/" + path, *args))


def require(ok, message):
    if not ok:
        raise DevError(message)


def wait(label, probe, minutes):
    print(f"等待{label}…", flush=True)
    end = time.monotonic() + minutes * 60
    while time.monotonic() < end:
        if result := probe():
            return result
        time.sleep(10)
    raise DevError(f"等候{label}逾時，請查看 Actions 後重跑")


def ready(number, head, base=None):
    pr = json.loads(run("gh", "pr", "view", str(number), "--json",
                        "state,isDraft,headRefOid,baseRefOid,baseRefName,mergeable,statusCheckRollup"))
    require(pr["state"] == ("OPEN" if base else "MERGED") and not pr["isDraft"] and pr["baseRefName"] == "main",
            f"PR #{number} 已關閉、是草稿或目標分支變更")
    require(pr["headRefOid"] == head and (not base or pr["baseRefOid"] == base), "develop 或 main 已變動，請重新檢查")
    require(pr["mergeable"] != "CONFLICTING", f"PR #{number} 有衝突")
    passed = False
    for check in pr["statusCheckRollup"]:
        name = check.get("name") or check.get("context")
        state = check.get("conclusion") or check.get("state")
        if state in (None, "", "PENDING", "EXPECTED"):
            return False
        require(state == "SUCCESS", f"PR #{number} 的 {name} 未通過（{state}）")
        if name == "selftest" and check.get("workflowName") == "selftest":
            passed = True
    return passed and (not base or pr["mergeable"] == "MERGEABLE")


def release_commit(tag, used):
    head = run("git", "rev-parse", "origin/develop")
    base = run("git", "rev-parse", "origin/main")
    title = f"Release {tag}"
    prs = json.loads(run("gh", "pr", "list", "--head", "develop", "--base", "main",
                         "--state", "all", "--limit", "100", "--json",
                         "number,title,state,headRefOid,mergeCommit,isCrossRepository"))
    prs = [p for p in prs if not p["isCrossRepository"] and p["state"] != "CLOSED"]
    pr = next((p for p in prs if p["title"].split("：")[0] == title), None)
    if pr and pr["state"] == "MERGED":
        require(ready(pr["number"], pr["headRefOid"]), f"{title} 查不到成功的 selftest")
        return pr["headRefOid"], pr["mergeCommit"]["oid"]

    require(not used, f"{tag} 已存在，找不到對應的已合併發版 PR")
    require(pr or not any(p["state"] == "OPEN" for p in prs), "已有其他 develop → main PR，請先確認版本")
    tree = run("git", "rev-parse", head + "^{tree}")
    require(tree != run("git", "rev-parse", base + "^{tree}"), "develop 和 main 內容相同，沒有新版")
    require(run("git", "merge-tree", "--write-tree", base, head) == tree, "請先將 main 的變更整合到 develop")
    if not pr:
        pr = api("pulls", "-f", "head=develop", "-f", "base=main", "-f", f"title={title}")
    number = pr["number"]
    wait(f" PR #{number}（develop {head[:8]}）通過 selftest", lambda: ready(number, head, base), 30)
    merged = api(f"pulls/{number}/merge", "-X", "PUT", "-f", f"sha={head}", "-f", "merge_method=merge")
    require(merged["merged"], merged.get("message", "合併失敗"))
    return head, merged["sha"]


def publish(tag):
    run("git", "fetch", "--no-tags", "origin", "develop", "main")
    ref = f"refs/tags/{tag}"
    refs = run("git", "ls-remote", "origin", ref, ref + "^{}")
    remote = {name: sha for sha, name in (line.split() for line in refs.splitlines())}
    local = run("git", "tag", "--list", tag)
    head, commit = release_commit(tag, remote or local)
    run("git", "fetch", "--no-tags", "origin", "main")
    require(run("git", "rev-parse", "origin/main") == commit, f"main 已不在發版 PR 的合併點 {commit}")
    require(run("git", "rev-parse", commit + "^{tree}") == run("git", "rev-parse", head + "^{tree}"),
            "合併內容與檢查過的 develop 不同")
    if local:
        require(run("git", "cat-file", "-t", ref) == "tag" and run("git", "rev-parse", ref + "^{}") == commit,
                f"本地 {tag} 不是指向 {commit} 的 annotated tag")
    if remote:
        require(remote.get(ref + "^{}") == commit, f"遠端 {tag} 不是指向 {commit} 的 annotated tag")
    else:
        if not local:
            run("git", "tag", "-a", tag, commit, "-m", f"Release {tag}")
        run("git", "push", "origin", ref)
    return commit


def deployed(tag, commit):
    runs = api(f"actions/workflows/release.yml/runs?event=push&head_sha={commit}")["workflow_runs"]
    job = next((r for r in runs if r["head_branch"] == tag and r["head_sha"] == commit), None)
    if not job or job["status"] != "completed":
        return False
    url = job["html_url"]
    require(job["conclusion"] == "success", f"發版 {job['conclusion']}，修正後在 Actions 重跑失敗項目：{url}")
    jobs = api(f"actions/runs/{job['id']}/jobs")["jobs"]
    passed = {j["name"] for j in jobs if j["conclusion"] == "success"}
    require({"image (web)", "image (worker)", "deploy / deploy"} <= passed, f"建置或部署未完成：{url}")
    return True


def verify(prod, tag):
    fmt = "{{.Config.Image}} {{.State.Status}} {{.State.Health.Status}}"
    for service in ("web", "worker"):
        cmd = shlex.join([prod.runtime, "inspect", "--format", fmt, f"{prod.project}-{service}-1"])
        actual = run("/usr/bin/ssh", prod.ssh, "-o", "BatchMode=yes", cmd)
        expected = f"ghcr.io/ponywen0819/newsletter-ops-{service}:{tag} running healthy"
        require(actual == expected, f"{service} 預期 {expected}，實際為 {actual}")
        print(actual)


def release(tag):
    require(re.fullmatch(r"v(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*)){2}", tag), "用法：npm run release -- vX.Y.Z")
    prod = target("prod", load_env())
    require(not prod.ssh.startswith("-"), "請檢查 NEWSLETTER_PROD_SSH")
    labels = {"self-hosted", "linux", "x64", "docker"}
    runners = api("actions/runners")["runners"]
    require(any(r["status"] == "online" and labels <= {v["name"].lower() for v in r["labels"]} for r in runners),
            "沒有符合 selftest 的自架 runner 在線，請確認 Docker 和 runner 已啟動")
    commit = publish(tag)
    wait(f" {tag}（{commit[:8]}）建置與部署", lambda: deployed(tag, commit), 75)
    verify(prod, tag)


if __name__ == "__main__":
    try:
        release(sys.argv[1] if len(sys.argv) == 2 else "")
    except (DevError, OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
        sys.exit(f"發版停止：{exc}")
