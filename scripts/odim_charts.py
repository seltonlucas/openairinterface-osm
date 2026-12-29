"""Build and check the Helm repository in packages/.

    python3 -m scripts.odim_charts build --source CHECKOUT [--helm helm]
    python3 -m scripts.odim_charts check

charts.json pins the upstream chart repository and the commit the charts come from, and lists the changes made to upstream files
(patches). build packages each listed chart, with its sub-charts, from a clean checkout of that commit with the patches applied to a
copy, and replaces packages/ only when every chart was built. check needs no helm: it compares packages/ with index.yaml and the pin,
patches included.
"""
import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
PIN_KEYS = {"source", "commit", "directory", "charts"}
OPTIONAL_KEYS = {"patches"}
PATCH_KEYS = {"file", "old", "new"}
COMMIT = re.compile(r"[0-9a-f]{40}")
CHART = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
SOURCE = re.compile(r"https://[A-Za-z0-9._/-]+")
DIRECTORY = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*")
PACKAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\.tgz")


class ChartError(Exception):
    pass


def load_pin(root=ROOT):
    """The validated contents of charts.json."""
    try:
        pin = json.loads((Path(root) / "charts.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ChartError("charts.json cannot be read: %s" % error) from None
    if not isinstance(pin, dict) or not PIN_KEYS <= set(pin) <= PIN_KEYS | OPTIONAL_KEYS:
        raise ChartError("charts.json must have the keys %s and may have %s" % (", ".join(sorted(PIN_KEYS)), ", ".join(sorted(OPTIONAL_KEYS))))
    if not isinstance(pin["source"], str) or not SOURCE.fullmatch(pin["source"]):
        raise ChartError("source must be an https URL")
    if not isinstance(pin["commit"], str) or not COMMIT.fullmatch(pin["commit"]):
        raise ChartError("commit must be a full 40 character SHA-1")
    directory = pin["directory"]
    if not isinstance(directory, str) or not DIRECTORY.fullmatch(directory) or ".." in directory.split("/"):
        raise ChartError("directory must be a relative path inside the source")
    names = pin["charts"]
    if not isinstance(names, list) or not names or not all(isinstance(name, str) and CHART.fullmatch(name) for name in names) or len(set(names)) != len(names):
        raise ChartError("charts must be a nonempty list of distinct chart names")
    pin["patches"] = load_patches(pin.get("patches", []))
    return pin


def load_patches(patches):
    """The validated patches: each replaces one text, found exactly once, in one file below the chart directory."""
    if not isinstance(patches, list):
        raise ChartError("patches must be a list")
    seen = set()
    for number, patch in enumerate(patches, 1):
        if not isinstance(patch, dict) or set(patch) != PATCH_KEYS:
            raise ChartError("patch %d must have exactly the keys %s" % (number, ", ".join(sorted(PATCH_KEYS))))
        name, old, new = patch["file"], patch["old"], patch["new"]
        if not isinstance(name, str) or not DIRECTORY.fullmatch(name) or ".." in name.split("/"):
            raise ChartError("patch %d: file must be a relative path inside the chart directory" % number)
        if not all(isinstance(text, str) and text.strip() for text in (old, new)) or old in new:
            raise ChartError("patch %d: old and new must be nonempty texts, and new must not contain old" % number)
        if (name, old) in seen:
            raise ChartError("patch %d repeats an earlier patch" % number)
        seen.add((name, old))
    return patches


def apply_patches(tree, patches):
    """Replace the old text of each patch, which must occur exactly once, in a copy of the chart directory."""
    for patch in patches:
        path = Path(tree) / patch["file"]
        try:
            data = path.read_bytes()
        except OSError:
            raise ChartError("patch of %s: the file is not in the chart directory" % patch["file"]) from None
        old, new = patch["old"].encode("utf-8"), patch["new"].encode("utf-8")
        count = data.count(old)
        if count != 1:
            raise ChartError("patch of %s: the old text occurs %d times, not once" % (patch["file"], count))
        path.write_bytes(data.replace(old, new))


def run(command, cwd=None):
    """(exit code, output) of a command that reads no input."""
    try:
        done = subprocess.run(command, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=900)
    except (OSError, subprocess.TimeoutExpired) as error:
        return 127, str(error)
    return done.returncode, done.stdout + done.stderr


def build(source, root=ROOT, helm="helm", runner=run):
    """Package the pinned charts from a checkout and replace packages/. Returns the package file names."""
    pin = load_pin(root)
    source = Path(source)
    code, output = runner(["git", "-C", str(source), "rev-parse", "HEAD"])
    head = output.strip()
    if code or head != pin["commit"]:
        raise ChartError("the checkout is at %s but charts.json pins %s" % (head[:12] or "no commit", pin["commit"][:12]))
    code, output = runner(["git", "-C", str(source), "status", "--porcelain"])
    if code or output.strip():
        raise ChartError("the checkout has uncommitted changes")
    with tempfile.TemporaryDirectory() as scratch:
        work, built = Path(scratch) / "tree", Path(scratch) / "packages"
        shutil.copytree(source / pin["directory"], work)  # helm writes charts/ and Chart.lock, so it works on a copy
        apply_patches(work, pin["patches"])
        built.mkdir()
        for chart in pin["charts"]:
            code, output = runner([helm, "package", chart, "--dependency-update", "--destination", str(built)], cwd=str(work))
            if code:
                raise ChartError("helm package %s failed: %s" % (chart, output.strip()[-300:]))
        code, output = runner([helm, "repo", "index", str(built)])
        if code:
            raise ChartError("helm repo index failed: " + output.strip()[-300:])
        packages = sorted(built.glob("*.tgz"))
        if len(packages) != len(pin["charts"]) or not (built / "index.yaml").is_file():
            raise ChartError("helm did not produce one package per chart and an index")
        target = Path(root) / "packages"
        target.mkdir(exist_ok=True)
        for old in [*target.glob("*.tgz"), target / "index.yaml"]:
            if old.exists():
                old.unlink()
        for new in [*packages, built / "index.yaml"]:
            shutil.copy2(new, target / new.name)
    return [path.name for path in packages]


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read_chart(path, chart):
    """(Chart.yaml mapping, member names) of a package, read without unpacking it."""
    with tarfile.open(path, "r:gz") as archive:
        names = archive.getnames()
        return yaml.safe_load(archive.extractfile(chart + "/Chart.yaml").read().decode("utf-8")), names


def patched_files(path, patch):
    """The contents of the package members that are the file of a patch: a file of the chart itself or of a sub-chart."""
    with tarfile.open(path, "r:gz") as archive:
        return [archive.extractfile(member).read().decode("utf-8", "replace") for member in archive.getmembers()
                if member.isfile() and (member.name == patch["file"] or member.name.endswith("/charts/" + patch["file"]))]


def embedded(names, chart, dependency):
    """True when the package carries the dependency, as a directory or as an archive."""
    prefix = "%s/charts/%s" % (chart, dependency)
    return any(name.startswith(prefix + "/") or (name.startswith(prefix + "-") and name.endswith(".tgz")) for name in names)


def check(root=ROOT):
    """The disagreements between charts.json, packages/index.yaml and the packages. An empty list means they agree."""
    root = Path(root)
    try:
        pin = load_pin(root)
    except ChartError as error:
        return [str(error)]
    packages = root / "packages"
    try:
        index = yaml.safe_load((packages / "index.yaml").read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as error:
        return ["packages/index.yaml cannot be read: %s" % error]
    entries = index.get("entries") if isinstance(index, dict) else None
    if not isinstance(entries, dict):
        return ["packages/index.yaml has no entries"]
    problems = []
    if sorted(entries) != sorted(pin["charts"]):
        problems.append("the index lists %s but charts.json lists %s" % (sorted(entries), sorted(pin["charts"])))
    listed, readable = set(), []
    for name, versions in sorted(entries.items()):
        if not isinstance(versions, list) or len(versions) != 1 or not isinstance(versions[0], dict):
            problems.append("%s: the index must list exactly one version" % name)
            continue
        entry = versions[0]
        urls = entry.get("urls") or []
        if len(urls) != 1 or not PACKAGE.fullmatch(str(urls[0])):
            problems.append("%s: urls must be one bare package file name, not %r" % (name, urls))
            continue
        url = urls[0]
        listed.add(url)
        path = packages / url
        if not path.is_file():
            problems.append("%s: %s is missing" % (name, url))
            continue
        if digest(path) != entry.get("digest"):
            problems.append("%s: the digest of %s differs from the index" % (name, url))
        try:
            chart, names = read_chart(path, name)
        except (KeyError, OSError, tarfile.TarError, yaml.YAMLError):
            problems.append("%s: %s is not a chart package named %s" % (name, url, name))
            continue
        if not isinstance(chart, dict) or chart.get("name") != name or str(chart.get("version")) != str(entry.get("version")):
            problems.append("%s: Chart.yaml of %s disagrees with the index entry" % (name, url))
            continue
        readable.append(path)
        for dependency in chart.get("dependencies") or []:
            wanted = dependency.get("name") if isinstance(dependency, dict) else None
            if not wanted or not embedded(names, name, wanted):
                problems.append("%s: the dependency %s is not inside %s" % (name, wanted, url))
    for patch in pin["patches"]:
        found = [(path.name, text) for path in readable for text in patched_files(path, patch)]
        if not found:
            problems.append("patch of %s: the file is in no package" % patch["file"])
        for url, text in found:
            if patch["old"] in text or patch["new"] not in text:
                problems.append("patch of %s: %s carries the upstream text, not the patch" % (patch["file"], url))
    for stray in sorted(item.name for item in packages.glob("*.tgz") if item.name not in listed):
        problems.append("%s is in packages/ but not listed in the index" % stray)
    return problems


def main(argv=None):
    parser = argparse.ArgumentParser(prog="scripts.odim_charts", description="Build and check the Helm repository in packages/.")
    commands = parser.add_subparsers(dest="command", required=True)
    builder = commands.add_parser("build")
    builder.add_argument("--source", required=True, help="a clean checkout of the pinned commit")
    builder.add_argument("--helm", default="helm", help="the helm binary (default: helm)")
    commands.add_parser("check")
    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            print("built " + ", ".join(build(args.source, helm=args.helm)))
        problems = check()
    except ChartError as error:
        print("error: " + str(error), file=sys.stderr)
        return 1
    for problem in problems:
        print("problem: " + problem, file=sys.stderr)
    if not problems:
        print("packages/ matches charts.json and the index")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
