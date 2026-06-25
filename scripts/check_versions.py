#!/usr/bin/env python3
import json
import re
import shlex
import subprocess
import sys
from datetime import datetime
from json import JSONDecodeError
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
WATCHLIST = ROOT / "watchlist.yml"
STATE = ROOT / "state.json"
REPORTS = ROOT / "reports"
RUNS = ROOT / "runs"
CACHE = ROOT / ".cache"
TZ = "America/Santo_Domingo"
REMOTE_ERRORS = (HTTPError, URLError, TimeoutError, subprocess.CalledProcessError, subprocess.TimeoutExpired, JSONDecodeError)
RISK_WORDS = ("breaking", "security", "migration", "migrate", "deprecated", "deprecation", "removed", "fix", "bug")


def version_from(text):
    match = re.search(r"\d+(?:\.\d+)+(?:[-+][0-9A-Za-z.-]+)?", text or "")
    return match.group(0) if match else None


def cache_path(url):
    parsed = urlparse(url)
    parts = [part for part in parsed.path.split("/") if part]
    if parsed.netloc == "api.github.com" and len(parts) >= 4 and parts[0] == "repos":
        owner, repo = parts[1], parts[2]
        if parts[3:] == ["releases", "latest"]:
            return CACHE / f"github_release__{owner}__{repo}__latest.json"
        if parts[3] == "releases":
            return CACHE / f"github_release__{owner}__{repo}__releases.json"
    if parsed.netloc == "registry.npmjs.org" and parts[-1:] == ["latest"]:
        package = "__".join(parts[:-1]).replace("@", "at_")
        return CACHE / f"npm__{package}__latest.json"
    return None


def fetch_json(url):
    request = Request(url, headers={"Accept": "application/json", "User-Agent": "codex-library-watch"})
    try:
        with urlopen(request, timeout=20) as response:
            return json.loads(response.read().decode())
    except URLError:
        result = subprocess.run(
            ["curl", "-fsSL", "-H", "Accept: application/json", "-H", "User-Agent: codex-library-watch", url],
            capture_output=True,
            text=True,
            timeout=20,
            check=True,
        )
        return json.loads(result.stdout)


def get_json(url):
    cached = cache_path(url)
    try:
        data = fetch_json(url)
        if cached:
            cached.parent.mkdir(exist_ok=True)
            cached.write_text(json.dumps(data, indent=2) + "\n")
        return data
    except REMOTE_ERRORS:
        if cached and cached.exists():
            return json.loads(cached.read_text())
        raise


def remote_error(exc):
    if isinstance(exc, HTTPError):
        return f"REMOTE_ERROR:http {exc.code} for {exc.url}"
    if isinstance(exc, subprocess.CalledProcessError):
        url = exc.cmd[-1] if exc.cmd else "unknown-url"
        return f"REMOTE_ERROR:curl exit {exc.returncode} for {url}"
    return f"REMOTE_ERROR:{exc}"


def source_url(package):
    source_type = package.get("source_type")
    source = package.get("source")
    if source_type == "github_release" and source:
        return f"https://github.com/{source}/releases"
    if source_type == "npm" and source:
        return f"https://www.npmjs.com/package/{quote(source)}"
    return None


def release_url(package, version):
    source = package.get("source")
    if package.get("source_type") == "github_release" and source and version:
        return f"https://github.com/{source}/releases/tag/v{version}"
    return source_url(package)


def latest_version(package):
    source_type = package.get("source_type")
    source = package.get("source")
    if not source or source_type == "NEEDS_SOURCE":
        return None, "NEEDS_SOURCE"
    try:
        if source_type == "github_release":
            data = get_json(f"https://api.github.com/repos/{source}/releases/latest")
            return (data.get("tag_name") or "").lstrip("v") or None, None
        if source_type == "npm":
            data = get_json(f"https://registry.npmjs.org/{source}/latest")
            return data.get("version"), None
    except REMOTE_ERRORS as exc:
        return None, remote_error(exc)
    return None, f"UNKNOWN_SOURCE_TYPE:{source_type}"


def impact_lines(body):
    lines = []
    for raw in (body or "").splitlines():
        line = raw.strip(" -*\t")
        if line and any(word in line.lower() for word in RISK_WORDS):
            lines.append(line[:220])
        if len(lines) == 3:
            break
    return lines or ["No changelog impact found"]


def release_notes(package, from_version, to_version):
    if package.get("source_type") != "github_release":
        return None, "Changelog unavailable: unsupported source type."
    source = package.get("source")
    if not source or not to_version:
        return None, "Changelog unavailable: missing exact source or target version."
    try:
        releases = get_json(f"https://api.github.com/repos/{source}/releases?per_page=30")
    except REMOTE_ERRORS as exc:
        return None, f"Changelog unavailable: {remote_error(exc)}"

    notes = []
    in_range = not from_version
    for release in releases:
        version = (release.get("tag_name") or "").lstrip("v")
        if version == to_version:
            in_range = True
        if in_range and version:
            notes.append({
                "version": version,
                "url": release.get("html_url"),
                "impact": impact_lines(release.get("body")),
            })
        if in_range and from_version and version == from_version:
            notes.pop()
            break
    return notes or None, None


def update_method(package):
    if package.get("update_command"):
        return package["update_command"]
    command = ((package.get("local_check") or {}).get("command") or "").strip()
    tool = shlex.split(command)[0] if command else ""
    if tool == "rtk":
        return "rtk upgrade"
    return "Update method needs confirmation"


def installed_version(package):
    command = ((package.get("local_check") or {}).get("command") or "").strip()
    if not command:
        return False, None, "NO_LOCAL_CHECK"
    try:
        result = subprocess.run(
            shlex.split(command),
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except FileNotFoundError:
        return False, None, None
    except subprocess.TimeoutExpired as exc:
        return False, None, type(exc).__name__
    text = "\n".join([result.stdout, result.stderr])
    return result.returncode == 0, version_from(text), None if result.returncode == 0 else text.strip()


def status(installed, update_available, remote_changed, error):
    if error:
        return error
    if update_available:
        return "Update disponible"
    if remote_changed:
        return "Nueva version remota"
    if not installed:
        return "Sin local"
    return "Sin cambios"


def build_result(package, previous):
    installed, installed_v, local_error = installed_version(package)
    current_latest, remote_error = latest_version(package)
    previous_latest = previous.get("latest_version")
    reported_latest = previous_latest if remote_error and previous_latest else current_latest
    update_available = bool(installed_v and reported_latest and installed_v != reported_latest)
    remote_changed = bool(previous_latest and current_latest and previous_latest != current_latest)
    notes = None
    notes_error = None
    if update_available or remote_changed:
        from_version = installed_v if update_available else previous_latest
        notes, notes_error = release_notes(package, from_version, reported_latest)

    return {
        "id": package["id"],
        "display_name": package["display_name"],
        "installed": installed,
        "installed_version": installed_v,
        "previous_latest_version": previous_latest,
        "latest_version": reported_latest,
        "update_available": update_available,
        "remote_changed": remote_changed,
        "source": f"{package.get('source_type')}:{package.get('source')}" if package.get("source") else package.get("source_type"),
        "source_url": source_url(package),
        "release_url": release_url(package, reported_latest),
        "error": remote_error or local_error,
        "status": status(installed, update_available, remote_changed, remote_error),
        "changelog": notes,
        "changelog_error": notes_error,
        "update_command": update_method(package),
    }


def write_markdown(report, run_at, results):
    changes = [
        f"- {item['display_name']} nueva version remota: {item['previous_latest_version']} -> {item['latest_version']}."
        for item in results
        if item["remote_changed"]
    ]
    lines = [
        "# Library Watchlist Report",
        "",
        f"Ejecucion: {run_at:%Y-%m-%d %I:%M %p}",
        "Frecuencia: cada 2 dias",
        f"Zona horaria: {TZ}",
        "",
        "## Resumen",
        "",
        "| Libreria | Local | Version instalada | Ultima version anterior | Ultima version actual | Update disponible | Cambio remoto | Error | Estado |",
        "|---|---:|---:|---:|---:|---:|---:|---|---|",
    ]
    for item in results:
        lines.append(
            f"| {item['display_name']} | {'Si' if item['installed'] else 'No'} | {item['installed_version'] or '-'} | "
            f"{item['previous_latest_version'] or '-'} | {item['latest_version'] or '-'} | "
            f"{'Si' if item['update_available'] else 'No'} | {'Si' if item['remote_changed'] else 'No'} | "
            f"{item['error'] or '-'} | {item['status']} |"
        )
    lines += ["", "## Cambios detectados", "", *(changes or ["- Sin cambios remotos detectados."])]
    lines += ["", "## Impacto y actualizacion", ""]
    actionable = [item for item in results if item["update_available"] or item["remote_changed"]]
    if actionable:
        for item in actionable:
            lines += [f"### {item['display_name']}", "", f"- Rango: {item['installed_version'] or item['previous_latest_version'] or '-'} -> {item['latest_version'] or '-'}"]
            lines.append(f"- Release: {item['release_url'] or '-'}")
            if item["changelog_error"]:
                lines.append(f"- Impacto: {item['changelog_error']}")
            else:
                for release in item["changelog"] or []:
                    lines.append(f"- {release['version']}:")
                    for impact in release["impact"]:
                        lines.append(f"  - {impact}")
            lines.append(f"- Como actualizar: {item['update_command']}")
            lines.append("")
    else:
        lines.append("- No hay paquetes con update disponible ni cambio remoto; changelog no revisado.")
    lines += ["", "## Precauciones", "", "- Revisar changelog oficial antes de actualizar.", "- Actualizar una herramienta a la vez.", "- Correr checks locales despues de actualizar.", "- Tener cambios actuales guardados o commiteados antes de tocar herramientas."]
    report.write_text("\n".join(lines) + "\n")


def main():
    config = json.loads(WATCHLIST.read_text())
    state = json.loads(STATE.read_text()) if STATE.exists() else {"packages": {}}
    now = datetime.now(ZoneInfo(TZ))
    stamp = f"{now:%Y-%m-%d-%H%M}"
    results = [build_result(package, (state.get("packages") or {}).get(package["id"], {})) for package in config.get("packages", [])]

    next_state = {
        "last_run_at": now.isoformat(),
        "packages": {
            item["id"]: {
                "latest_version": item["latest_version"],
                "installed_version": item["installed_version"],
                "installed": item["installed"],
                "source": item["source"],
            }
            for item in results
        },
    }
    STATE.write_text(json.dumps(next_state, indent=2) + "\n")

    REPORTS.mkdir(exist_ok=True)
    RUNS.mkdir(exist_ok=True)
    json_report = RUNS / f"{stamp}.json"
    md_report = RUNS / f"{stamp}.md"
    payload = {"run_at": now.isoformat(), "timezone": TZ, "packages": results}
    json_report.write_text(json.dumps(payload, indent=2) + "\n")
    write_markdown(md_report, now, results)
    print(f"Report: {md_report}")
    print(f"JSON: {json_report}")


def self_test():
    assert version_from("rtk 1.10.0") == "1.10.0"
    assert cache_path("https://api.github.com/repos/a/b/releases/latest").name == "github_release__a__b__latest.json"
    assert cache_path("https://api.github.com/repos/a/b/releases?per_page=30").name == "github_release__a__b__releases.json"
    assert cache_path("https://registry.npmjs.org/@scope/pkg/latest").name == "npm__at_scope__pkg__latest.json"
    print("self-test ok")


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        self_test()
    else:
        main()
