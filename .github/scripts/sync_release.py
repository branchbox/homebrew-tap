"""Prepare only BranchBox's four Homebrew archives from its public stable release."""

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.request import urlopen

SOURCE = "https://github.com/branchbox/branchbox/releases"
RELEASES = "repos/branchbox/branchbox/releases/"
TAP = "branchbox/homebrew-tap"
FORMULA = Path("Formula/branchbox.rb")
VERSION = r"(?:0|[1-9][0-9]*)"
SEMVER = rf"{VERSION}\.{VERSION}\.{VERSION}"
HEX = r"[0-9a-f]{64}"
TARGETS = ("x86_64-apple-darwin", "aarch64-apple-darwin",
           "x86_64-unknown-linux-gnu", "aarch64-unknown-linux-gnu")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def download(url, limit=524288):
    with urlopen(url, timeout=30) as response:
        data = response.read(limit + 1)
    require(len(data) <= limit, "oversized release response")
    return data


def metadata(fixture=False):
    endpoint = RELEASES + ("tags/v0.14.0" if fixture else "latest")
    if os.getenv("GITHUB_ACTIONS") == "true" and os.getenv("GH_TOKEN"):
        return json.loads(subprocess.check_output(["gh", "api", "--hostname", "github.com", endpoint]))
    return json.loads(download("https://api.github.com/" + endpoint))


def sha(data):
    return hashlib.sha256(data).hexdigest()


def release(metadata, fetch=download):
    tag = metadata["tag_name"]
    require(re.fullmatch("v" + SEMVER, tag) and metadata["draft"] is False
            and metadata["prerelease"] is False and metadata["published_at"]
            and metadata["html_url"] == f"{SOURCE}/tag/{tag}", "not a public stable release")
    version = tag[1:]
    names = [f"branchbox-{version}-{target}.tar.gz" for target in TARGETS]
    expected = set(names) | {f"branchbox-{version}-x86_64-pc-windows-msvc.zip",
                             f"branchbox-local-vm-image-{version}-x86_64.tar.gz"}
    base = f"{SOURCE}/download/{tag}/"
    assets = {}
    for asset in metadata["assets"]:
        name = asset["name"]
        require(name not in assets, "duplicate asset")
        require(asset["state"] == "uploaded" and asset["size"] > 0
                and asset["browser_download_url"] == base + name
                and re.fullmatch("sha256:" + HEX, asset["digest"]), "invalid asset")
        assets[name] = asset["digest"][7:]
    require(assets.keys() == expected | {"checksums.txt"}, "unexpected asset set")
    manifest = fetch(base + "checksums.txt", 16384)
    require(sha(manifest) == assets.pop("checksums.txt"), "manifest digest mismatch")
    hashes = {}
    for line in manifest.decode("ascii").splitlines():
        digest, name = line.split()
        require(name not in hashes, "duplicate checksum")
        hashes[name] = digest
    require(hashes == assets, "checksums disagree with GitHub asset digests")
    return version, [hashes[name] for name in names]


def render(text, version, hashes):
    require(re.fullmatch(SEMVER, version) and len(hashes) == len(TARGETS)
            and all(re.fullmatch(HEX, digest) for digest in hashes), "invalid planned release")
    require(re.findall(r"^  on_(\w+) do$", text, re.M) == ["macos", "linux"],
            "unexpected platform blocks")
    current, = re.findall(r'^  version "(' + SEMVER + ')"$', text, re.M)
    require(tuple(map(int, version.split("."))) >= tuple(map(int, current.split("."))),
            "refusing rollback")
    require(len(re.findall(r"^\s*(?:version|url|sha256) ", text, re.M)) == 9,
            "unexpected formula fields")
    result = text.replace(f'  version "{current}"', f'  version "{version}"', 1)
    for target, digest in zip(TARGETS, hashes):
        url = SOURCE + "/download/v#{version}/branchbox-#{version}-" + target + ".tar.gz"
        cpu = "intel" if target.startswith("x86_64") else "arm"
        prefix = f'    on_{cpu} do\n      url "{url}"\n      sha256 "'
        old, = re.findall("^" + re.escape(prefix) + "(" + HEX + ')"$', text, re.M)
        result = result.replace(prefix + old, prefix + digest, 1)
    require(current != version or result == text, "same version with different bytes")
    return result


def verify_archives(version, hashes, fetch=download):
    for target, digest in zip(TARGETS, hashes):
        url = f"{SOURCE}/download/v{version}/branchbox-{version}-{target}.tar.gz"
        require(sha(fetch(url, 64 * 1024 * 1024)) == digest, f"{target} archive digest mismatch")


def api(endpoint, **fields):
    cmd = ["gh", "api", "--hostname", "github.com", f"repos/{TAP}/{endpoint}"]
    if fields:
        cmd.extend(["--method", "POST", "--input", "-"])
    return json.loads(subprocess.check_output(cmd, input=json.dumps(fields).encode() if fields else None))


def propose(base, version, formula):
    branch = f"automation/branchbox-v{version}"
    require(api("git/ref/heads/main")["object"]["sha"] == base, "tap main advanced")
    # A maintainer can already be updating the formula on a differently named branch.
    pulls = api("pulls?state=open&base=main&per_page=100")
    require(len(pulls) < 100, "review open PRs manually before proposing")
    for pull in pulls:
        files = api(f"pulls/{int(pull['number'])}/files?per_page=100")
        require(len(files) < 100 and all(str(FORMULA) not in
                (item["filename"], item.get("previous_filename")) for item in files),
                "pending formula change or incomplete PR file list")
    require(not api(f"git/matching-refs/heads/{branch}"), "proposal already exists")
    title = f"chore: update formula to v{version}"
    parent = api(f"git/commits/{base}")["tree"]["sha"]
    tree = api("git/trees", base_tree=parent, tree=[
        dict(path=str(FORMULA), mode="100644", type="blob", content=formula)
    ])
    commit = api("git/commits", message=title, tree=tree["sha"], parents=[base])
    # Create only. Neither an existing proposal nor main can be moved by this request.
    api("git/refs", ref=f"refs/heads/{branch}", sha=commit["sha"])
    pr = api("pulls", head=branch, base="main", title=title, draft=True,
             body=f"[Stable release]({SOURCE}/tag/v{version}). Review all independent tap checks before merging.")
    print(pr["html_url"])


def main(mode):
    require(mode in ("plan", "verify", "propose"), "unknown mode")
    if mode == "propose":
        require(os.getenv("GITHUB_ACTIONS") == "true" and os.getenv("GH_TOKEN")
                and os.getenv("GITHUB_REPOSITORY") == TAP and os.getenv("GITHUB_REF") == "refs/heads/main"
                and os.getenv("GITHUB_EVENT_NAME") in ("schedule", "workflow_dispatch"),
                "only trusted default-branch runs can propose")
    require(not FORMULA.is_symlink(), "unexpected formula symlink")
    if mode == "verify":
        version, hashes = os.environ["VERSION"], os.environ["PLANNED_HASHES"].split(",")
    else:
        version, hashes = release(metadata())
    current = FORMULA.read_text()
    candidate = render(current, version, hashes)
    checksum = sha(candidate.encode())
    changed = current != candidate
    print(f"v{version} changed={changed} formula_sha256={checksum}")
    if mode == "plan":
        if changed or os.getenv("GITHUB_EVENT_NAME") == "pull_request":
            verify_archives(version, hashes)
            print("Verified all four public Homebrew archives")
        if os.getenv("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a") as out:
                print(f"changed={str(changed).lower()}\nversion={version}\nchecksum={checksum}", file=out)
                print("hashes=" + ",".join(hashes), file=out)
    else:
        require(checksum == os.environ["PLANNED_SHA256"], "candidate changed after planning")
    if mode == "propose":
        if changed:
            propose(os.environ["GITHUB_SHA"], version, candidate)
    elif changed:
        FORMULA.write_text(candidate)


if __name__ == "__main__":
    main(sys.argv[1])
