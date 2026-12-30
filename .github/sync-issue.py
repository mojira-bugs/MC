"""Preview or synchronize numbered public Mojira reports with GitHub issues."""

import argparse
import html
import json
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone
from functools import cache
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlsplit


OWNER = "mojira-bugs"
PLACEHOLDER_LABEL = "placeholder"
MIRROR = "https://mojira.dev"
UPDATE_OVERLAP = timedelta(days=1)
EPOCH = "1970-01-01T00:00:00+00:00"
UNSUPPORTED_BODY_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
GITHUB_REFERENCE = re.compile(
    r"(?<![\w@.+/-])@[\w-]+(?:/[\w-]+)?"
    r"|(?<![\w/#])(?:[\w.-]+/[\w.-]+)?#\d+\b"
)
STATES = {"Open": "open", "Reopened": "open", "In Progress": "open",
          "Resolved": "closed", "Closed": "closed"}


class PauseSync(Exception):
    pass


class UncertainGitHubResponse(PauseSync):
    pass


class Description(HTMLParser):
    def __init__(self, source_url):
        super().__init__(convert_charrefs=False)
        self.source_url = source_url
        self.depth = 0
        self.code_depth = 0
        self.in_adf_wrapper = False
        self.found = False
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if not self.depth:
            if tag == "div" and "issue-description" in dict(attrs).get("class", "").split():
                self.found = True
                self.depth = 1
            return
        if tag == "div":
            self.depth += 1
            if self.depth == 2 and "adf" in dict(attrs).get("class", "").split():
                self.in_adf_wrapper = True
                return
        if tag in {"code", "pre"}:
            self.code_depth += 1
        self.handle_startendtag(tag, attrs)

    def handle_startendtag(self, tag, attrs):
        if not self.depth:
            return
        self.parts.append(f"<{tag}")
        for name, value in attrs:
            if value is None:
                self.parts.append(f" {name}")
                continue
            if name in {"href", "src"}:
                value = urljoin(self.source_url, value)
                if urlsplit(value).scheme not in {"http", "https"}:
                    continue
            self.parts.append(f' {name}="{html.escape(value, quote=True)}"')
        self.parts.append(">")

    def handle_endtag(self, tag):
        if tag == "div" and self.depth:
            self.depth -= 1
            if self.depth == 1 and self.in_adf_wrapper:
                self.in_adf_wrapper = False
                return
        if self.depth:
            if tag in {"code", "pre"}:
                self.code_depth -= 1
            self.parts.append(f"</{tag}>")

    def handle_data(self, data):
        if not self.depth:
            return
        if not self.code_depth:
            data = GITHUB_REFERENCE.sub(r"<code>\g<0></code>", data)
        self.parts.append(data)

    def handle_entityref(self, name):
        self.handle_data(f"&{name};")

    def handle_charref(self, name):
        self.handle_data(f"&#{name};")


def fetch(url, *, missing_allowed=False, decoding_errors="strict"):
    result = subprocess.run(
        ["curl", "-sSL", "--max-time", "30", "--write-out", "\n%{http_code}", url],
        capture_output=True, encoding="utf-8", errors=decoding_errors, check=True,
    )
    body, status = result.stdout.rsplit("\n", 1)
    if status == "404" and missing_allowed:
        return None
    if status != "200":
        raise SystemExit(f"{url} returned HTTP {status}")
    return body


def github(repository, path, deadline, method="GET", payload=None, *, missing_allowed=False):
    command = ["gh", "api", "--include", "-X", method, f"repos/{repository}/{path}"]
    if payload is not None:
        command.extend(["--input", "-"])
    retries = 0
    while True:
        try:
            result = subprocess.run(
                command, input=json.dumps(payload) if payload is not None else None,
                capture_output=True, text=True, timeout=30,
            )
        except subprocess.TimeoutExpired:
            result = None
        headers, _, body = result.stdout.partition("\n\n") if result else ("", "", "")
        message = result.stderr.strip() if result else "request timed out"
        status = headers.splitlines()[0].split()[1] if headers.startswith("HTTP/") else ""
        if result and result.returncode == 0:
            try:
                response = json.loads(body)
            except json.JSONDecodeError:
                message = "invalid JSON response"
            else:
                if method != "GET":
                    time.sleep(1)
                return response
        if (result is None or result.returncode == 0 or status in {"500", "502", "503", "504"}
                or "unexpected end of json input" in message.lower()
                or message.lower() == "eof"):
            if method == "POST" or retries == 2 or time.monotonic() + 35 >= deadline:
                raise UncertainGitHubResponse(f"GitHub {method} {path}: {message or status}")
            retries += 1
            time.sleep(2 ** retries)
            continue
        fields = dict(
            (name.lower(), value.strip())
            for line in headers.splitlines()[1:]
            if ":" in line
            for name, value in [line.split(":", 1)]
        )
        if status == "404" and missing_allowed:
            return None
        if status not in {"403", "429"} or not (
            "retry-after" in fields or fields.get("x-ratelimit-remaining") == "0"
            or "rate limit" in message.lower() or status == "429"
        ):
            raise SystemExit(message)
        wait = max(1, int(fields.get("retry-after", "60")))
        if fields.get("x-ratelimit-remaining") == "0":
            wait = max(wait, int(fields.get("x-ratelimit-reset", "0")) - time.time() + 1)
        if time.monotonic() + wait + 60 >= deadline:
            raise PauseSync("GitHub rate limit extends past the soft deadline")
        print(f"GitHub rate limit. Retrying in {wait:.0f} seconds.", flush=True)
        time.sleep(wait)


def prepare(project, number):
    key = f"{project}-{number}"
    url = f"{MIRROR}/{key}"
    raw = fetch(f"{MIRROR}/api/v1/issues/{key}", missing_allowed=True)
    if raw is None:
        return {
            "title": f"[{key}] Placeholder",
            "body": "",
            "state": "open",
            "placeholder": True,
        }
    source = json.loads(raw)
    if source["key"] != key or source["status"] not in STATES:
        raise SystemExit("Unexpected source issue key or status")
    description = Description(url)
    # Mojira.dev can cut a UTF-8 sequence short in the HTML metadata.
    description.feed(fetch(url, decoding_errors="replace"))
    description.close()
    if not description.found or description.depth:
        raise SystemExit("Could not extract the Mojira description")
    body = subprocess.run(
        ["pandoc", "-f", "html", "-t", "gfm", "--wrap=none"],
        input="".join(description.parts), capture_output=True, text=True, check=True, timeout=30,
    ).stdout
    # GitHub rewrites embedded control characters, making the saved body differ.
    body = UNSUPPORTED_BODY_CONTROLS.sub("", body).strip()
    source_note = f"> [!NOTE]\n> [View {key} on mojira.dev]({url})"
    body = f"{body}\n\n{source_note}" if body else source_note
    if len(body) > 65536:
        raise SystemExit("Mojira description exceeds the GitHub issue body limit")
    return {"title": f"[{key}] {source['summary']}", "body": body,
            "state": STATES[source["status"]], "placeholder": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", help="Mojira project key, for example MC or MCPE")
    parser.add_argument("--from", dest="first", type=int, help="first issue in a manual range")
    parser.add_argument("--through", type=int, help="last issue in a manual range")
    parser.add_argument("--apply", action="store_true", help="publish issues")
    parser.add_argument("--checkpoint", type=Path, help="checkpoint for automatic publishing")
    parser.add_argument("--time-limit-minutes", type=int, default=340, help="soft run deadline")
    args = parser.parse_args()
    project = args.project.upper()
    if not re.fullmatch(r"[A-Z][A-Z0-9]*", project):
        parser.error("expected a Mojira project key such as MC or MCPE")
    first = args.first if args.first is not None else 1
    if args.through is not None and not 1 <= first <= args.through:
        parser.error("expected 1 <= --from <= --through")
    if args.first is not None and args.through is None:
        parser.error("--from requires --through")
    if args.time_limit_minutes < 1:
        parser.error("--time-limit-minutes must be positive")

    deadline = time.monotonic() + args.time_limit_minutes * 60
    if not args.apply and args.through is not None:
        for number in range(first, args.through + 1):
            if time.monotonic() >= deadline:
                break
            payload = prepare(project, number)
            labels = [PLACEHOLDER_LABEL] if payload.pop("placeholder") else []
            print(json.dumps({"number": number, **payload, "labels": labels}, ensure_ascii=False))
        return

    repository = f"{OWNER}/{project}"
    if args.through is None and not args.apply:
        latest = latest_number(project)
        print(f"Automatic sync would reconcile {project} through {project}-{latest}.")
        return

    try:
        if args.through is not None:
            highest = github_highest(repository, project, deadline)
            if first > highest + 1:
                raise SystemExit(f"Start at or before {project}-{highest + 1} to preserve issue numbering")
            for number in range(first, args.through + 1):
                check_deadline(deadline)
                sync_issue(repository, project, number, highest, deadline)
            return
        checkpoint = args.checkpoint or Path(f".mojira-sync-{project.lower()}.json")
        sync_automatically(repository, project, checkpoint, deadline)
    except PauseSync as pause:
        print(pause, flush=True)


def check_deadline(deadline):
    if time.monotonic() >= deadline:
        raise PauseSync("Soft deadline reached. Progress will resume on the next run.")


def source_page(project, sort, page=1):
    query = urlencode({"project": project, "sort": sort, "sort_dir": "desc",
                       "page": page, "limit": 100})
    return json.loads(fetch(f"{MIRROR}/api/v1/issues?{query}"))["issues"]


def source_number(project, key):
    match = re.fullmatch(rf"{project}-([1-9][0-9]*)", key)
    if not match:
        raise SystemExit(f"Unexpected Mojira key {key}")
    return int(match[1])


def latest_number(project):
    recent = source_page(project, "created") + source_page(project, "updated")
    if not recent:
        raise SystemExit(f"Mojira returned no reports for {project}")
    return max(source_number(project, issue["key"]) for issue in recent)


def verify_identity(issue, project, number):
    if (issue["number"] != number or "pull_request" in issue
            or not issue["title"].startswith(f"[{project}-{number}] ")):
        raise SystemExit(f"GitHub #{issue['number']} does not match {project}-{number}")


def github_highest(repository, project, deadline):
    issues = github(repository, "issues?state=all&sort=created&direction=desc&per_page=1", deadline)
    if not issues:
        return 0
    highest = issues[0]["number"]
    verify_identity(issues[0], project, highest)
    return highest


@cache
def ensure_placeholder_label(repository, deadline):
    label = github(repository, f"labels/{PLACEHOLDER_LABEL}", deadline, missing_allowed=True)
    if label is None:
        github(repository, "labels", deadline, "POST", {
            "name": PLACEHOLDER_LABEL,
            "color": "ededed",
            "description": "Reserves the number of an unavailable Mojira report",
        })


def sync_issue(repository, project, number, highest, deadline):
    payload = prepare(project, number)
    placeholder = payload.pop("placeholder")
    if placeholder:
        ensure_placeholder_label(repository, deadline)

    if number <= highest:
        issue = github(repository, f"issues/{number}", deadline)
    else:
        creation = {"title": payload["title"], "body": payload["body"]}
        if placeholder:
            creation["labels"] = [PLACEHOLDER_LABEL]
        try:
            issue = github(repository, "issues", deadline, "POST", creation)
        except UncertainGitHubResponse as error:
            issue = github(repository, f"issues/{number}", deadline, missing_allowed=True)
            if issue is None:
                raise PauseSync(f"{error}. GitHub #{number} was not found. The next run will resume here.") from error
    verify_identity(issue, project, number)

    labels = [label["name"] for label in issue["labels"]]
    other_labels = [label for label in labels if label.casefold() != PLACEHOLDER_LABEL]
    has_placeholder_label = len(labels) != len(other_labels)
    changes = issue_changes(issue, payload)
    if has_placeholder_label != placeholder:
        changes["labels"] = other_labels + ([PLACEHOLDER_LABEL] if placeholder else [])
    if changes:
        issue = github(repository, f"issues/{number}", deadline, "PATCH", changes)

    if (issue_changes(issue, payload)
            or any(label["name"].casefold() == PLACEHOLDER_LABEL for label in issue["labels"]) != placeholder):
        raise SystemExit(f"GitHub #{number} did not match the requested fields")
    print(issue["html_url"], flush=True)


def issue_changes(issue, payload):
    # GitHub represents an empty issue body as null.
    current = {**issue, "body": issue.get("body") or ""}
    return {field: value for field, value in payload.items() if current.get(field) != value}


def save_checkpoint(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state), encoding="utf-8")
    temporary.replace(path)


def sync_automatically(repository, project, checkpoint, deadline):
    started = datetime.now(timezone.utc)
    highest = github_highest(repository, project, deadline)
    if checkpoint.exists():
        state = json.loads(checkpoint.read_text(encoding="utf-8"))
        if state["project"] != project or state["verified"] > highest:
            raise SystemExit("Checkpoint does not match the destination repository")
    else:
        # Without a checkpoint, reconcile the last issue in case its close was interrupted.
        state = {"project": project, "verified": max(0, highest - 1),
                 "updated": EPOCH if highest else started.isoformat(), "processed": {}}
        save_checkpoint(checkpoint, state)
    latest = latest_number(project)
    for number in range(state["verified"] + 1, max(latest, highest) + 1):
        check_deadline(deadline)
        sync_issue(repository, project, number, highest, deadline)
        state["verified"] = number
        save_checkpoint(checkpoint, state)

    # Keep the lower bound fixed across resumptions, including the first catch-up pass.
    cutoff = datetime.fromisoformat(state["updated"]) - UPDATE_OVERLAP
    window_end = datetime.fromisoformat(state.setdefault("window_end", started.isoformat()))
    save_checkpoint(checkpoint, state)
    page = 1
    while True:
        check_deadline(deadline)
        reports = source_page(project, "updated", page)
        for report in reports:
            check_deadline(deadline)
            updated = datetime.fromisoformat(report["updated_date"])
            if updated < cutoff:
                break
            key = report["key"]
            number = source_number(project, key)
            if (updated > window_end or number > state["verified"]
                    or state["processed"].get(key) == report["updated_date"]):
                continue
            sync_issue(repository, project, number, state["verified"], deadline)
            state["processed"][key] = report["updated_date"]
            save_checkpoint(checkpoint, state)
        else:
            if len(reports) == 100:
                page += 1
                continue
        break
    state.update(updated=window_end.isoformat(), processed={})
    del state["window_end"]
    save_checkpoint(checkpoint, state)


if __name__ == "__main__":
    main()
