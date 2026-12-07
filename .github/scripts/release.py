"""Prepare and publish the Git commit and tag for a WLED Schedule release."""

from dataclasses import asdict, dataclass
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys


MANIFEST = Path("custom_components/wled_schedule/manifest.json")
STABLE_VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
BOT = "github-actions[bot]"
BOT_EMAIL = f"41898282+{BOT}@users.noreply.github.com"


def run(*args, stdin=None, env=None):
    return subprocess.run(
        args, check=True, input=stdin, stdout=subprocess.PIPE, text=True, env=env
    ).stdout.strip()


def git(*args):
    return run("git", *args)


def version_parts(version):
    match = STABLE_VERSION.fullmatch(version) if isinstance(version, str) else None
    if not match:
        raise ValueError(f"Expected a stable X.Y.Z version, got {version!r}.")
    return tuple(int(part) for part in match.groups())


def bump_version(current, previous_tag, bump):
    base = version_parts(current)
    if previous_tag:
        base = max(base, version_parts(previous_tag.removeprefix("v")))
    index = {"major": 0, "minor": 1, "patch": 2}[bump]
    parts = [*base[:index], base[index] + 1, *([0] * (2 - index))]
    return ".".join(map(str, parts))


def releases(repository):
    pages = json.loads(run(
        "gh", "api", "--paginate", "--slurp", f"repos/{repository}/releases?per_page=100"
    ))
    return [release for page in pages for release in page]


def latest_stable_tag(published_releases):
    tags = [
        release["tag_name"]
        for release in published_releases
        if not release["draft"]
        and not release["prerelease"]
        and STABLE_VERSION.fullmatch(release["tag_name"].removeprefix("v"))
    ]
    return max(tags, key=lambda tag: version_parts(tag.removeprefix("v")), default="")


def manifest():
    data = json.loads(MANIFEST.read_text())
    requirements = data.get("requirements", [])
    if (
        data.get("domain") != "wled_schedule"
        or not isinstance(requirements, list)
        or not all(isinstance(item, str) for item in requirements)
    ):
        raise ValueError("Check the integration domain and requirements in the manifest.")
    hacs = json.loads(Path("hacs.json").read_text())
    if (
        not isinstance(hacs.get("name"), str)
        or not hacs["name"].strip()
        or hacs.get("content_in_root")
        or hacs.get("zip_release")
    ):
        raise ValueError("Configure HACS to install the integration from the tagged source.")
    return data


@dataclass
class ReleasePlan:
    version: str
    previous_tag: str
    date: str
    sha: str = ""

    def commit(self, source, run_id):
        version_parts(self.version)
        data = manifest()
        original = MANIFEST.read_text()
        pattern = rf'("version"\s*:\s*")({re.escape(data["version"])})(")'
        updated, replacements = re.subn(
            pattern, lambda match: match[1] + self.version + match[3], original, count=1
        )
        if replacements != 1 or json.loads(updated) != (data | {"version": self.version}):
            raise ValueError("Could not update the version in the integration manifest.")
        MANIFEST.write_text(updated)
        git("add", "--", str(MANIFEST))
        # Both jobs create the same commit object from the same parent, tree, and metadata.
        message = (
            f"Release WLED Schedule {self.version}\n\n"
            f"Release-Run: {run_id}\n"
            f"Previous-Release: {self.previous_tag or 'none'}\n"
        )
        commit = run(
            "git", "-c", "commit.gpgsign=false", "commit-tree", git("write-tree"), "-p", source,
            stdin=message,
            env=os.environ | {
                "GIT_AUTHOR_NAME": BOT,
                "GIT_AUTHOR_EMAIL": BOT_EMAIL,
                "GIT_COMMITTER_NAME": BOT,
                "GIT_COMMITTER_EMAIL": BOT_EMAIL,
                "GIT_AUTHOR_DATE": self.date,
                "GIT_COMMITTER_DATE": self.date,
            },
        )
        if self.sha and self.sha != commit:
            raise ValueError("The release commit differs from the commit selected for testing.")
        self.sha = commit


def fetch_branch(branch_ref):
    git("fetch", "--no-tags", "origin", branch_ref)
    return git("rev-parse", "FETCH_HEAD")


def resume_plan(source, branch_tip, run_id):
    sha = git(
        "log", "--first-parent", "--format=%H", "-1",
        f"--grep=^Release-Run: {run_id}$", f"{source}..{branch_tip}",
    )
    if not sha or git("rev-list", "--parents", "-n", "1", sha) != f"{sha} {source}":
        raise ValueError("The default branch moved. Start a new release run from its current tip.")
    data = json.loads(git("show", f"{sha}:{MANIFEST}"))
    previous_tag = git("show", "-s", "--format=%(trailers:key=Previous-Release,valueonly)", sha)
    return ReleasePlan(
        data["version"], "" if previous_tag == "none" else previous_tag,
        git("show", "-s", "--format=%cI", sha), sha,
    )


def prepare(repository, source, branch_ref, run_id):
    # Checkout fetched the default branch along with the workflow's selected commit.
    branch_name = branch_ref.removeprefix("refs/heads/")
    branch_tip = git("rev-parse", "--verify", f"refs/remotes/origin/{branch_name}")
    if branch_tip == source:
        previous_tag = latest_stable_tag(releases(repository))
        version = bump_version(manifest()["version"], previous_tag, os.environ["RELEASE_BUMP"])
        plan = ReleasePlan(version, previous_tag, datetime.now(UTC).isoformat(timespec="seconds"))
    else:
        plan = resume_plan(source, branch_tip, run_id)
    plan.commit(source, run_id)
    git("checkout", "--quiet", "--detach", plan.sha)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        print(f"plan={json.dumps(asdict(plan))}", file=output)


def remote_tag_commit(tag_ref):
    rows = git("ls-remote", "--tags", "origin", tag_ref, f"{tag_ref}^{{}}")
    refs = {ref: sha for sha, ref in (line.split() for line in rows.splitlines())}
    return refs.get(f"{tag_ref}^{{}}", refs.get(tag_ref))


def release_notes(repository, plan):
    base_url = f"https://github.com/{repository}"
    commit_range = plan.sha
    previous_ref = f"refs/tags/{plan.previous_tag}"
    if plan.previous_tag:
        git("fetch", "--no-tags", "origin", previous_ref)
        previous_sha = git("rev-parse", "FETCH_HEAD^{commit}")
        git("merge-base", "--is-ancestor", previous_sha, plan.sha)
        commit_range = f"{previous_sha}..{plan.sha}"
    notes = ["## Changes", ""]
    for line in git("log", "--format=%H%x09%s", commit_range).splitlines():
        sha, _, subject = line.partition("\t")
        subject = re.sub(r"([\\`*_{}\[\]<>])", r"\\\1", subject)
        notes.append(f"- {subject} ([{sha[:7]}]({base_url}/commit/{sha}))")
    if plan.previous_tag:
        notes.extend(["", f"[Full changelog]({base_url}/compare/{plan.previous_tag}...{plan.version})"])
    return "\n".join(notes) + "\n"


def publish(repository, source, branch_ref, run_id):
    plan = ReleasePlan(**json.loads(os.environ["RELEASE_PLAN"]))
    if not plan.sha:
        raise ValueError("The workflow did not provide a tested release commit.")
    plan.commit(source, run_id)
    branch_tip = fetch_branch(branch_ref)
    tag_ref = f"refs/tags/{plan.version}"
    tag_commit = remote_tag_commit(tag_ref)
    if tag_commit and tag_commit != plan.sha:
        raise ValueError(f"Tag {plan.version} already points to a different commit.")

    published = releases(repository)
    existing = next((release for release in published if release["tag_name"] == plan.version), None)
    if existing:
        if existing["draft"] or existing["prerelease"] or tag_commit != plan.sha:
            raise ValueError(f"An existing release for {plan.version} needs review before publishing.")
        url = existing["html_url"]
    else:
        latest_tag = latest_stable_tag(published)
        if latest_tag != plan.previous_tag:
            raise ValueError("The latest published version changed. Start a new release run from the default branch.")
        notes = release_notes(repository, plan)
        if branch_tip == source:
            refs = [f"{plan.sha}:{branch_ref}"]
            if not tag_commit:
                refs.append(f"{plan.sha}:{tag_ref}")
            # The release commit is a direct child of source. The lease also rejects a concurrent push.
            git("push", "--atomic", f"--force-with-lease={branch_ref}:{source}", "origin", *refs)
        else:
            git("merge-base", "--is-ancestor", plan.sha, branch_tip)
            if not tag_commit:
                git("push", "origin", f"{plan.sha}:{tag_ref}")
        if remote_tag_commit(tag_ref) != plan.sha:
            raise ValueError(f"Tag {plan.version} does not point to the tested commit.")
        url = run(
            "gh", "release", "create", plan.version, "--repo", repository, "--verify-tag",
            "--title", f"WLED Schedule {plan.version}", "--notes-file", "-", stdin=notes,
        )

    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as summary:
        print(f"Release [{plan.version}]({url}) points to `{plan.sha}`.", file=summary)


if __name__ == "__main__":
    try:
        {"prepare": prepare, "publish": publish}[sys.argv[1]](
            os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_SHA"],
            os.environ["GITHUB_REF"], os.environ["GITHUB_RUN_ID"],
        )
    except (ValueError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
