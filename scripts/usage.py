"""Amostras de armazenamento e estimativa semanal de execução em repositórios privados."""
import argparse
from calendar import monthrange
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

DEFAULT = Path.home() / ".local/state/project-usage/usage.json"
# Milésimos de dólar por minuto nos runners padrão. Veja README para a fonte.
PRICES = {"ubuntu": 6, "ubuntu-slim": 2, "windows": 10, "macos": 62}
STORAGE = 0.35
COMPUTE = 9


def api(path):
    data = subprocess.check_output(["gh", "api", "--hostname", "github.com", path], timeout=60)
    return json.loads(data)


def pages(path, key=None):
    for page in range(1, 11):
        data = api(path + ("&" if "?" in path else "?") + f"per_page=100&page={page}")
        items = data[key] if key else data
        if not isinstance(items, list):
            raise ValueError("Resposta inesperada do GitHub")
        yield from items
        if len(items) < 100:
            return
    raise ValueError("Consulta no limite de paginação. Confira o painel de cobrança")


def projects(owner):
    repos = []
    for repo in pages("user/repos?affiliation=owner&visibility=private"):
        name = repo["full_name"]
        if (not repo["private"] or not re.fullmatch(re.escape(owner) + r"/[A-Za-z0-9_.-]+", name)
                or name.split("/")[1] in (".", "..") or name in repos):
            raise ValueError("Inventário de repositórios privados inconsistente")
        repos.append(name)
    if not repos:
        raise ValueError("Nenhum projeto privado visível")
    return repos


def stored(repos):
    return sum(item["size_in_bytes"] for repo in repos
               for item in pages(f"repos/{repo}/actions/artifacts", "artifacts")
               if not item["expired"])


def instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def price(job):
    labels = [item.lower() for item in job["labels"]]
    if len(labels) != 1 or not (job["runner_name"] or "").startswith("GitHub Actions"):
        return None
    label = labels[0]
    if label == "ubuntu-slim":
        platform = label
    elif re.fullmatch(r"(ubuntu|windows|macos)-(latest|[0-9]+(?:\.[0-9]+)?)", label):
        platform = label.split("-")[0]
    else:
        return None
    duration = (instant(job["completed_at"]) - instant(job["started_at"])).total_seconds()
    return math.ceil(max(duration, 0) / 60) * PRICES[platform]


def compute(repos, now):
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    # Uma reexecução de outro mês pode ter jobs neste ciclo.
    since = (start - timedelta(days=31)).date()
    charges = {}
    unknown = 0
    for repo in repos:
        path = f"repos/{repo}/actions/runs"
        for run in pages(f"{path}?created=%3E%3D{since}", "workflow_runs"):
            if instant(run["updated_at"]) < start or run["path"].startswith("dynamic/dependabot/"):
                continue
            jobs = f"{path}/{int(run['id'])}/jobs?filter=all"
            for job in pages(jobs, "jobs"):
                if (not job["completed_at"] or not job["started_at"] or not job["runner_name"]
                        or not start <= instant(job["started_at"]) <= now):
                    continue
                cost = price(job)
                if cost is None:
                    unknown += 1
                else:
                    charges[job["id"]] = cost
    return dict(at=now.isoformat(), estimated_usd=sum(charges.values()) / 1000,
                jobs=len(charges), unknown_jobs=unknown)


def sample(previous, now):
    owner = api("user")["login"]
    if previous and owner != previous["owner"]:
        raise ValueError("A conta de gh mudou")
    month = now.strftime("%Y-%m")
    if previous.get("month") != month:
        previous = {}
    repos = projects(owner)
    hours = dict(previous.get("hours", {}))
    hour = (now.day - 1) * 24 + now.hour
    hours[str(hour)] = stored(repos)
    bill = previous.get("compute")
    if not bill or instant(bill["at"]).date().isocalendar()[:2] != now.date().isocalendar()[:2]:
        bill = compute(repos, now)
    return dict(owner=owner, month=month, at=now.isoformat(), projects=len(repos),
                hours=hours, compute=bill)


def summary(data):
    now = instant(data["at"])
    total = 24 * monthrange(now.year, now.month)[1]
    elapsed = (now.day - 1) * 24 + now.hour + 1
    sizes = data["hours"]
    active = sizes[str(elapsed - 1)] / 2**30
    seen = sum(sizes.values()) / 2**30 / total
    forecast = seen + (total - elapsed) * active / total
    checks = []
    if forecast >= STORAGE:
        checks.append("Revisar armazenamento no GitHub")
    if data["compute"]["estimated_usd"] >= COMPUTE:
        checks.append("Revisar execução no GitHub")
    return dict(sampled_at=data["at"], private_repos=data["projects"], compute=data["compute"],
                current_gb=round(active, 6), sampled_gb_month=round(seen, 6),
                projected_gb_month=round(forecast, 6), missing_hours=elapsed - len(sizes),
                review=checks, limits=dict(gb_month=STORAGE, usd=COMPUTE),
                scope="Estimativa parcial. Confirme uso e saldo no painel de cobrança do GitHub.")


def write(path, state):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        name = Path(stream.name)
        json.dump(state, stream)
    try:
        os.replace(name, path)
    finally:
        name.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=DEFAULT)
    parser.add_argument("--sample", action="store_true")
    args = parser.parse_args()
    try:
        data = json.loads(args.state.read_bytes()) if args.state.exists() else {}
        if args.sample:
            data = sample(data, datetime.now(timezone.utc))
            write(args.state, data)
        if not data:
            raise ValueError("Sem amostras. Confira o serviço project-usage")
        print(json.dumps(summary(data), ensure_ascii=False))
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"Consulta incompleta. {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
