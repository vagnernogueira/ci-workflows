"""Remove só temporários de CLI identificados pela publicação e evidência originais."""
import argparse
import base64
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import zipfile

if __package__:
    from . import delivery, policy, release
else:
    import delivery
    import policy
    import release

require = release.require
CENTRAL = "vagnernogueira/ci-workflows/.github/workflows/release-cli.yml@"
MAX_EVIDENCE = 1024 * 1024


def decode(raw):
    return json.loads(raw, object_pairs_hook=delivery.unique_object)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def gh(endpoint, *args):
    return subprocess.check_output(["gh", "api", "--hostname", "github.com", endpoint, *args],
                                   timeout=60)


def api(endpoint):
    return decode(gh(endpoint))


def artifacts(prefix):
    pages = decode(gh(prefix + "/artifacts?per_page=100", "--paginate", "--slurp"))
    return [a for page in pages for a in page["artifacts"] if not a["expired"]]


def evidence(repo, artifact, run, attempt):
    require(0 < artifact["size_in_bytes"] <= MAX_EVIDENCE, "Tamanho da evidência inválido")
    data = gh(f"repos/{repo}/actions/artifacts/{int(artifact['id'])}/zip")
    require("sha256:" + digest(data) == artifact["digest"], "ZIP da evidência divergente")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        name = release.evidence_name(run, attempt)
        require(archive.namelist() == [name] and archive.getinfo(name).file_size <= MAX_EVIDENCE,
                "Arquivo de evidência inesperado")
        return archive.read(name)


def verify(repo, run, items, tag_release, raw, plan):
    """Uma cópia verificável na release é pré-condição para cada exclusão."""
    rid, sha, tag = str(run["id"]), run["head_sha"], run["head_branch"]
    record = decode(raw)
    proof = release.marker(rid, record["attempt"], raw)
    require(record["schema"] == 1 and record["repository"] == repo and record["run"] == rid
            and record["sha"] == sha and record["tag"] == tag and record["plan"] == plan
            and record["manifest"] == dict(plan, run=f"https://github.com/{repo}/actions/runs/{rid}"),
            "Evidência não pertence ao plano e à execução")
    require(tag_release["tag_name"] == tag and tag_release["name"] == tag
            and tag_release["target_commitish"] == sha and not tag_release["draft"]
            and tag_release["published_at"] and tag_release["author"]["login"] == release.BOT
            and tag_release["prerelease"] == (plan["action"] == "prerelease")
            and proof in (tag_release.get("body") or "").splitlines(), "Release sem vínculo")
    expected = record["assets"]
    require(set(expected) == set(plan["outputs"]) | {"delivery-release.json", "SHA256SUMS"}
            and all(re.fullmatch(r"[a-f0-9]{64}", h) for h in expected.values()),
            "Conjunto de hashes inválido")
    manifest = (json.dumps(record["manifest"], indent=2) + "\n").encode()
    checksum = "".join(f"{expected[n]}  {n}\n" for n in sorted(expected) if n != "SHA256SUMS")
    require(digest(manifest) == expected["delivery-release.json"]
            and digest(checksum.encode()) == expected["SHA256SUMS"], "Manifesto ou hashes divergentes")
    uploaded = tag_release["assets"]
    require(len(uploaded) == len(expected) and all(a["state"] == "uploaded" for a in uploaded)
            and {a["name"]: a["digest"] for a in uploaded} ==
                {n: "sha256:" + h for n, h in expected.items()}, "Assets incompletos ou divergentes")
    expected_names = {"cli-" + item["output"] for item in plan["matrix"]}
    return sorted((a["id"], a["name"], a["size_in_bytes"]) for a in items
                  if a["name"] in expected_names and type(a["id"]) is int and a["id"] > 0
                  and a["workflow_run"]["id"] == run["id"] and a["workflow_run"]["head_sha"] == sha
                  and a["workflow_run"]["head_branch"] == tag)


def candidates(repo, rid, pins):
    prefix = f"repos/{repo}"
    address = f"{prefix}/actions/runs/{rid}"
    run = api(address)
    if (run["status"] != "completed" or run["conclusion"] != "success" or run["event"] != "push"
            or run["path"] != ".github/workflows/delivery.yml"):
        return []
    sha, tag = run["head_sha"], run["head_branch"]
    require(run["id"] == rid and run["repository"]["full_name"] == repo
            and re.fullmatch("[a-f0-9]{40}", sha), "Execução divergente")
    if not any(w["path"] == CENTRAL + w["sha"] and policy.classify(pins, w["sha"]).status
               in ("target", "accepted") for w in run.get("referenced_workflows", [])):
        return []
    metadata = api(f"{prefix}/contents/delivery.json?ref={sha}")
    data = decode(base64.b64decode(metadata["content"]))
    plan = dict(delivery.plan(data, tag), sha=sha, single=len(data["components"]) == 1)
    if plan["profile"] != "cli":
        return []
    require(api(f"{prefix}/commits/refs/tags/{tag}")["sha"] == sha, "Tag alterada")
    published = api(f"{prefix}/releases/tags/{tag}")
    items = artifacts(address)
    proofs = [a for a in items if re.fullmatch(f"delivery-evidence-{rid}-[1-9][0-9]*", a["name"])]
    require(proofs, "Evidência original ausente")
    first = min(proofs, key=lambda a: int(a["name"].split("-")[-1]))
    attempt = int(first["name"].split("-")[-1])
    raw = evidence(repo, first, str(rid), attempt)
    require(decode(raw)["attempt"] == attempt, "Tentativa divergente")
    return verify(repo, run, items, published, raw, plan)


def cleanup(repo, pins, apply):
    require(re.fullmatch(r"[A-Za-z0-9][\w-]*/[A-Za-z0-9][\w.-]*", repo), "Repositório inválido")
    info = api("repos/" + repo)
    require(info["full_name"] == repo, "Repositório redirecionado")
    if not info["private"] or info["archived"]:
        return
    active = artifacts(f"repos/{repo}/actions")
    runs = {int(a["workflow_run"]["id"]) for a in active
            if a["name"].startswith("cli-") and a.get("workflow_run")}
    for rid in sorted(runs):
        plan = candidates(repo, rid, pins)
        if not plan:
            continue
        print(json.dumps(dict(repo=repo, run=rid, preview=plan)), flush=True)
        if apply:
            require(plan == candidates(repo, rid, pins), "Mudança após a prévia")
            for aid, name, size in plan:
                gh(f"repos/{repo}/actions/artifacts/{aid}", "--method", "DELETE", "--silent")
                print(json.dumps(dict(repo=repo, run=rid, deleted=aid, name=name, bytes=size)),
                      flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fleet", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    fleet = decode(args.fleet.read_bytes())
    pins = policy.from_fleet(fleet)
    failed = False
    for repo, config in fleet["projects"].items():
        if not config.get("pending"):
            try:
                cleanup(repo, pins, args.apply)
            except (OSError, ValueError, KeyError, TypeError, IndexError, zipfile.BadZipFile,
                    subprocess.SubprocessError) as exc:
                failed = True
                print(f"{repo}: limpeza interrompida. {exc}", file=sys.stderr)
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
