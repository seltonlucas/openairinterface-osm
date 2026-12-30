"""Offline checks of the Helm repository in packages/ and of the tool that builds it."""
import ast
import hashlib
import io
import json
import re
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

import yaml

from scripts import odim_charts as charts

ROOT = Path(__file__).resolve().parents[1]
COMMIT = "0123456789abcdef0123456789abcdef01234567"
# What the cluster P1 builds (microk8s 1.26) serves. A chart that starts to need anything else would fail at the first deployment.
SERVED_BY_1_26 = {
    ("v1", "ConfigMap"),
    ("v1", "Secret"),
    ("v1", "Service"),
    ("v1", "ServiceAccount"),
    ("v1", "PersistentVolumeClaim"),
    ("apps/v1", "Deployment"),
    ("apps/v1", "StatefulSet"),
    ("batch/v1", "Job"),
    ("rbac.authorization.k8s.io/v1", "Role"),
    ("rbac.authorization.k8s.io/v1", "RoleBinding"),
    ("k8s.cni.cncf.io/v1", "NetworkAttachmentDefinition"),
}


def add(archive, name, text):
    data = text.encode("utf-8")
    info = tarfile.TarInfo(name)
    info.size = len(data)
    archive.addfile(info, io.BytesIO(data))


def write_package(directory, chart, version="v1.0", dependencies=(), embed="directory", inner_name=None, files=None):
    """A package file that looks like helm's: <chart>/Chart.yaml, with the dependencies below <chart>/charts/ and files, a mapping of
    paths below <chart>/ to their texts."""
    meta = {"apiVersion": "v2", "name": inner_name or chart, "version": version}
    if dependencies:
        meta["dependencies"] = [{"name": name, "version": version} for name in dependencies]
    path = Path(directory) / ("%s-%s.tgz" % (chart, version))
    with tarfile.open(path, "w:gz") as archive:
        add(archive, chart + "/Chart.yaml", yaml.safe_dump(meta))
        add(archive, chart + "/values.yaml", "{}\n")
        for name in dependencies if embed else ():
            if embed == "directory":
                add(archive, "%s/charts/%s/Chart.yaml" % (chart, name), "name: " + name + "\n")
            else:
                add(archive, "%s/charts/%s-%s.tgz" % (chart, name, version), "x")
        for name, text in (files or {}).items():
            add(archive, "%s/%s" % (chart, name), text)
    return path


def write_index(directory, chart, version, package, digest=None, urls=None):
    entry = {"apiVersion": "v2", "name": chart, "version": version, "urls": urls or [package.name],
             "digest": digest or hashlib.sha256(package.read_bytes()).hexdigest()}
    (Path(directory) / "index.yaml").write_text(yaml.safe_dump({"apiVersion": "v1", "entries": {chart: [entry]}}), encoding="utf-8")


def write_pin(root, names=("demo",), commit=COMMIT, **more):
    pin = {"source": "https://example.test/charts", "commit": commit, "directory": "core", "charts": list(names)}
    pin.update(more)
    (Path(root) / "charts.json").write_text(json.dumps(pin), encoding="utf-8")


def kdu_values(kdu="oai-5g-basic"):
    """The chart values that params.yaml hands to OSM for one KDU (OSM passes them to helm as a values file)."""
    params = yaml.safe_load((ROOT / "oai" / "oai-5g-basic" / "params.yaml").read_text(encoding="utf-8")) or {}
    for vnf in params.get("additionalParamsForVnf") or []:
        for item in vnf.get("additionalParamsForKdu") or []:
            if item.get("kdu_name") == kdu:
                return item.get("additionalParams") or {}
    return {}


IMAGE_LIST = ROOT / "oai" / "oai-5g-basic" / "images.txt"
# A fully qualified reference with a tag, a digest or both: what containerd stores and what the VM image build pulls.
QUALIFIED = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+(:[0-9]+)?(/[a-z0-9._-]+)+(:[A-Za-z0-9._-]+(@sha256:[0-9a-f]{64})?|@sha256:[0-9a-f]{64})$")
# A patch for the tests: the template of the scratch chart and what the patch makes of it.
TEMPLATE, PATCHED = "image: demo:latest\n", "image: docker.io/library/demo@sha256:" + "0" * 64 + "\n"
PATCH = {"file": "demo/templates/deployment.yaml", "old": TEMPLATE.strip(), "new": PATCHED.strip()}


def qualified(reference):
    """The reference after Docker's normalisation, which containerd applies to the image a pod names."""
    name, _, digest = reference.partition("@")
    tag = ""
    if ":" in name.rsplit("/", 1)[-1]:
        name, tag = name.rsplit(":", 1)
    first, _, rest = name.partition("/")
    if not rest or ("." not in first and ":" not in first and first != "localhost"):
        first, rest = "docker.io", name
    if first == "docker.io" and "/" not in rest:
        rest = "library/" + rest
    tag = tag or ("" if digest else "latest")
    return first + "/" + rest + (":" + tag if tag else "") + ("@" + digest if digest else "")


def image_list():
    lines = [line.strip() for line in IMAGE_LIST.read_text(encoding="utf-8").splitlines()]
    return [line for line in lines if line and not line.startswith("#")]


def pod_containers(documents):
    """Every container a rendered workload starts, init containers included."""
    found = []
    for item in documents:
        spec = item.get("spec") or {}
        if item.get("kind") == "CronJob":
            spec = spec.get("jobTemplate", {}).get("spec", {})
        pod = spec if item.get("kind") == "Pod" else spec.get("template", {}).get("spec", {})
        for key in ("initContainers", "containers"):
            found += pod.get(key) or []
    return found


def pod_images(documents):
    return [container["image"] for container in pod_containers(documents)]


def default_pull_policy(reference):
    """The imagePullPolicy Kubernetes sets for a container that names none: Always for the tag latest, or for no tag and no digest;
    IfNotPresent otherwise, so a reference by digest alone is IfNotPresent (pkg/apis/core/v1/defaults.go of Kubernetes)."""
    name, _, digest = reference.partition("@")
    tag = name.rsplit(":", 1)[1] if ":" in name.rsplit("/", 1)[-1] else ""
    if not tag and not digest:
        tag = "latest"
    return "Always" if tag == "latest" else "IfNotPresent"


def render_with_params():
    """helm template of the packaged chart with the values params.yaml gives OSM."""
    with tempfile.TemporaryDirectory() as scratch:
        path = Path(scratch) / "values.yaml"
        path.write_text(yaml.safe_dump(kdu_values()), encoding="utf-8")
        return subprocess.run(["helm", "template", "check", str(ROOT / "packages" / "oai-5g-basic-v2.2.tgz"), "--kube-version", "v1.26.0",
                               "-f", str(path)], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120)


class Scratch(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name)
        self.root = self.base / "repo"
        (self.root / "packages").mkdir(parents=True)


class RepositoryTests(unittest.TestCase):
    def test_the_packages_match_the_pin_and_the_index(self):
        self.assertEqual(charts.check(ROOT), [])

    def test_the_pin_is_valid(self):
        self.assertEqual(set(charts.load_pin(ROOT)), {"source", "commit", "directory", "charts", "patches"})


class PinTests(Scratch):
    def test_a_bad_pin_is_refused(self):
        cases = {
            "short commit": {"commit": "abc123"},
            "directory outside the source": {"directory": "../x"},
            "absolute directory": {"directory": "/etc"},
            "no charts": {"charts": []},
            "duplicate charts": {"charts": ["a", "a"]},
            "bad chart name": {"charts": ["Bad Name"]},
            "source without https": {"source": "http://example.test/c"},
            "extra key": {"extra": "x"},
        }
        for label, more in cases.items():
            with self.subTest(label):
                write_pin(self.root, **more)
                with self.assertRaises(charts.ChartError):
                    charts.load_pin(self.root)

    def test_a_missing_pin_is_refused(self):
        with self.assertRaises(charts.ChartError):
            charts.load_pin(self.root)

    def test_a_pin_without_patches_has_none(self):
        write_pin(self.root)
        self.assertEqual(charts.load_pin(self.root)["patches"], [])

    def test_a_bad_patch_is_refused(self):
        cases = {
            "not a list": PATCH,
            "missing key": [{"file": PATCH["file"], "old": PATCH["old"]}],
            "extra key": [dict(PATCH, why="x")],
            "file outside the directory": [dict(PATCH, file="../demo/x.yaml")],
            "absolute file": [dict(PATCH, file="/etc/x.yaml")],
            "empty old text": [dict(PATCH, old=" ")],
            "new text that keeps the old one": [dict(PATCH, new=PATCH["old"] + " # pinned")],
            "the same patch twice": [PATCH, PATCH],
        }
        for label, patches in cases.items():
            with self.subTest(label):
                write_pin(self.root, patches=patches)
                with self.assertRaises(charts.ChartError):
                    charts.load_pin(self.root)


class CheckTests(Scratch):
    def setUp(self):
        super().setUp()
        write_pin(self.root)
        self.packages = self.root / "packages"

    def good(self, **options):
        package = write_package(self.packages, "demo", dependencies=("sub",), **options)
        write_index(self.packages, "demo", "v1.0", package)
        return package

    def problems(self):
        return " | ".join(charts.check(self.root))

    def test_a_consistent_repository_has_no_problem(self):
        self.good()
        self.assertEqual(charts.check(self.root), [])

    def test_dependencies_may_be_embedded_as_archives(self):
        self.good(embed="archive")
        self.assertEqual(charts.check(self.root), [])

    def test_a_wrong_digest_in_the_index_is_reported(self):
        package = write_package(self.packages, "demo")
        write_index(self.packages, "demo", "v1.0", package, digest="0" * 64)
        self.assertIn("digest", self.problems())

    def test_a_stray_package_is_reported(self):
        self.good()
        write_package(self.packages, "other")
        self.assertIn("not listed", self.problems())

    def test_a_missing_package_is_reported(self):
        self.good().unlink()
        self.assertIn("missing", self.problems())

    def test_a_dependency_that_is_not_inside_the_package_is_reported(self):
        self.good(embed=None)
        self.assertIn("dependency sub", self.problems())

    def test_a_package_whose_chart_has_another_name_is_reported(self):
        package = write_package(self.packages, "demo", inner_name="renamed")
        write_index(self.packages, "demo", "v1.0", package)
        self.assertIn("disagrees", self.problems())

    def test_a_url_that_is_not_a_bare_file_name_is_reported(self):
        package = write_package(self.packages, "demo")
        write_index(self.packages, "demo", "v1.0", package, urls=["https://example.test/demo-v1.0.tgz"])
        self.assertIn("bare package file name", self.problems())

    def test_the_index_and_the_pin_must_list_the_same_charts(self):
        self.good()
        write_pin(self.root, names=("demo", "second"))
        self.assertIn("charts.json lists", self.problems())

    def test_a_missing_index_is_reported(self):
        self.assertIn("index.yaml", self.problems())

    def test_a_package_that_carries_each_patch_has_no_problem(self):
        write_pin(self.root, patches=[dict(PATCH, file="sub/templates/deployment.yaml")])
        self.good(files={"charts/sub/templates/deployment.yaml": PATCHED})
        self.assertEqual(charts.check(self.root), [])

    def test_a_package_without_a_patch_of_the_pin_is_reported(self):
        write_pin(self.root, patches=[dict(PATCH, file="sub/templates/deployment.yaml")])
        self.good(files={"charts/sub/templates/deployment.yaml": TEMPLATE})
        self.assertIn("carries the upstream text", self.problems())

    def test_a_patch_of_a_file_in_no_package_is_reported(self):
        write_pin(self.root, patches=[dict(PATCH, file="other/templates/deployment.yaml")])
        self.good()
        self.assertIn("in no package", self.problems())


class FakeHelm:
    """Stands in for git and helm: records the calls and writes what helm would write."""

    def __init__(self, head=COMMIT, dirty="", fail=None):
        self.head, self.dirty, self.fail, self.calls, self.template = head, dirty, fail, [], None

    def __call__(self, command, cwd=None):
        self.calls.append((command, cwd))
        if command[0] == "git":
            return (0, self.head + "\n") if "rev-parse" in command else (0, self.dirty)
        if command[1] == "package":
            if self.fail == "package":
                return 1, "boom"
            chart = command[2]
            assert (Path(cwd) / chart / "Chart.yaml").is_file(), "helm must run where the chart is"
            template = Path(cwd) / chart / "templates" / "deployment.yaml"
            self.template = template.read_text(encoding="utf-8") if template.is_file() else None
            files = {"templates/deployment.yaml": self.template} if self.template is not None else None
            write_package(command[command.index("--destination") + 1], chart, "v2.2", dependencies=("sub",), files=files)
            return 0, ""
        if command[1:3] == ["repo", "index"]:
            if self.fail == "index":
                return 1, "boom"
            directory = Path(command[3])
            package = sorted(directory.glob("*.tgz"))[0]
            write_index(directory, package.name.rsplit("-", 1)[0], "v2.2", package)
            return 0, ""
        raise AssertionError("unexpected command %r" % (command,))


class BuildTests(Scratch):
    def setUp(self):
        super().setUp()
        self.source = self.base / "upstream"
        (self.source / "core" / "demo").mkdir(parents=True)
        (self.source / "core" / "demo" / "Chart.yaml").write_text("name: demo\n", encoding="utf-8")
        (self.source / "core" / "demo" / "templates").mkdir()
        self.template = self.source / "core" / "demo" / "templates" / "deployment.yaml"
        self.template.write_text(TEMPLATE, encoding="utf-8")
        write_pin(self.root)
        stale = write_package(self.root / "packages", "demo", "v1.0")
        write_index(self.root / "packages", "demo", "v1.0", stale)
        self.before = self.snapshot()

    def snapshot(self):
        return {item.name: item.read_bytes() for item in (self.root / "packages").iterdir()}

    def test_build_replaces_the_packages_and_the_index(self):
        names = charts.build(self.source, self.root, runner=FakeHelm())
        self.assertEqual(names, ["demo-v2.2.tgz"])
        self.assertEqual(sorted(self.snapshot()), ["demo-v2.2.tgz", "index.yaml"])
        self.assertEqual(charts.check(self.root), [])

    def test_build_works_on_a_copy_and_leaves_the_checkout_alone(self):
        fake = FakeHelm()
        charts.build(self.source, self.root, runner=fake)
        directories = [Path(cwd).resolve() for command, cwd in fake.calls if command[0] != "git" and cwd]
        self.assertTrue(directories)
        self.assertFalse(any(item.is_relative_to(self.source.resolve()) for item in directories), "helm ran inside the checkout")

    def test_a_checkout_at_another_commit_is_refused_before_helm_runs(self):
        fake = FakeHelm(head="f" * 40)
        with self.assertRaises(charts.ChartError) as caught:
            charts.build(self.source, self.root, runner=fake)
        self.assertIn("pins", str(caught.exception))
        self.assertEqual(self.snapshot(), self.before)
        self.assertTrue(all(command[0] == "git" for command, _ in fake.calls), "helm must not run")

    def test_a_checkout_with_changes_is_refused(self):
        with self.assertRaises(charts.ChartError):
            charts.build(self.source, self.root, runner=FakeHelm(dirty=" M demo/values.yaml\n"))
        self.assertEqual(self.snapshot(), self.before)

    def test_build_patches_the_copy_and_the_package_passes_the_check(self):
        write_pin(self.root, patches=[PATCH])
        fake = FakeHelm()
        charts.build(self.source, self.root, runner=fake)
        self.assertEqual(fake.template, PATCHED, "helm did not package the patched file")
        self.assertEqual(self.template.read_text(encoding="utf-8"), TEMPLATE, "the checkout was changed")
        self.assertEqual(charts.check(self.root), [])

    def test_a_patch_that_does_not_match_once_is_refused_before_helm_runs(self):
        cases = {"old text missing": "image: other\n", "old text twice": TEMPLATE * 2, "file missing": None}
        for label, text in cases.items():
            with self.subTest(label):
                if text is None:
                    self.template.unlink()
                else:
                    self.template.write_text(text, encoding="utf-8")
                write_pin(self.root, patches=[PATCH])
                fake = FakeHelm()
                with self.assertRaises(charts.ChartError):
                    charts.build(self.source, self.root, runner=fake)
                self.assertEqual(self.snapshot(), self.before)
                self.assertTrue(all(command[0] == "git" for command, _ in fake.calls), "helm must not run")

    def test_a_failed_helm_leaves_the_packages_as_they_were(self):
        for stage in ("package", "index"):
            with self.subTest(stage):
                with self.assertRaises(charts.ChartError):
                    charts.build(self.source, self.root, runner=FakeHelm(fail=stage))
                self.assertEqual(self.snapshot(), self.before)


class ImageListTests(unittest.TestCase):
    def test_references_are_normalised_as_docker_does(self):
        digest = "sha256:" + "a" * 64
        cases = {
            "busybox:1.29": "docker.io/library/busybox:1.29",
            "busybox": "docker.io/library/busybox:latest",
            "docker.io/mysql:9.0.1": "docker.io/library/mysql:9.0.1",
            "oaisoftwarealliance/ims:latest": "docker.io/oaisoftwarealliance/ims:latest",
            "quay.io/org/tool": "quay.io/org/tool:latest",
            "localhost:5000/tool:1": "localhost:5000/tool:1",
            "org/tool@" + digest: "docker.io/org/tool@" + digest,
        }
        for reference, expected in cases.items():
            with self.subTest(reference=reference):
                self.assertEqual(qualified(reference), expected)

    def test_a_reference_is_qualified_with_a_tag_a_digest_or_both(self):
        digest = "@sha256:" + "a" * 64
        for reference in ("docker.io/library/busybox:1.29", "docker.io/org/tool" + digest, "docker.io/org/tool:1" + digest):
            with self.subTest(reference=reference):
                self.assertRegex(reference, QUALIFIED)
        for reference in ("docker.io/library/busybox", "busybox:1.29", "docker.io/org/tool@sha256:abc"):
            with self.subTest(reference=reference):
                self.assertNotRegex(reference, QUALIFIED)

    def test_kubernetes_pulls_again_only_a_latest_or_untagged_reference(self):
        digest = "@sha256:" + "a" * 64
        cases = {"busybox": "Always", "busybox:latest": "Always", "busybox:latest" + digest: "Always", "busybox:1.29": "IfNotPresent",
                 "busybox" + digest: "IfNotPresent", "localhost:5000/tool": "Always", "localhost:5000/tool:1": "IfNotPresent"}
        for reference, expected in cases.items():
            with self.subTest(reference=reference):
                self.assertEqual(default_pull_policy(reference), expected)

    def test_the_list_is_fully_qualified_sorted_and_unique(self):
        images = image_list()
        self.assertTrue(images, "images.txt lists no image")
        self.assertEqual([image for image in images if not QUALIFIED.match(image)], [])
        self.assertEqual(images, sorted(set(images)))


class ImsImageTests(unittest.TestCase):
    """The ims template names its image without a pull policy. With the tag latest Kubernetes asks the registry at every start, even
    on a VM whose image holds it (10.7 s in the chain of 2026-12-24); named by digest, the VM's copy is used. The digest names a copy
    on ghcr.io of the image latest pointed to, which stays when OAI moves latest; docs/charts.md says how it was made."""

    def test_the_packaged_ims_names_its_image_by_digest(self):
        with tarfile.open(ROOT / "packages" / "oai-5g-basic-v2.2.tgz") as archive:
            template = archive.extractfile("oai-5g-basic/charts/ims/templates/deployment.yaml").read().decode("utf-8")
        images = re.findall(r"^\s*image:\s*(\S+)\s*$", template, re.M)
        self.assertEqual(len(images), 1, images)
        self.assertRegex(images[0], r"^ghcr\.io/seltonlucas/oai-ims@sha256:[0-9a-f]{64}$")
        docs = (ROOT / "docs" / "charts.md").read_text(encoding="utf-8")
        self.assertTrue(images[0].split("@")[1] in docs, "docs/charts.md names another digest")
        self.assertNotIn("imagePullPolicy", template, "the template sets a policy now: check that it is not Always")
        self.assertEqual(default_pull_policy(images[0]), "IfNotPresent")
        self.assertIn(images[0], image_list())


class MysqlStartTests(unittest.TestCase):
    """MySQL 9 initialises its data directory before it answers a ping. On the lab's VMs that took longer than the chart's 50 s plus
    three failed liveness probes, and the kill in the middle left a data directory MySQL can no longer start from."""

    def test_params_give_mysql_at_least_the_ns_monitor_deadline(self):
        """On oai01 the first start answered after 469 s with the images already cached; a fresh VM pulls them at the same time and is
        slower. With a delay as long as the NS monitor's deadline, a slow first start ends as a monitor timeout, never as a corrupt database."""
        delay = kdu_values().get("mysql", {}).get("livenessProbe", {}).get("initialDelaySeconds")
        self.assertIsInstance(delay, int, "params.yaml must set mysql.livenessProbe.initialDelaySeconds")
        tree = ast.parse((ROOT / "scripts" / "odim_ns.py").read_text(encoding="utf-8"))
        deadlines = [keyword.value.value for node in ast.walk(tree) if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "add_argument"
                     and node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == "--timeout"
                     for keyword in node.keywords if keyword.arg == "default"]
        self.assertEqual(len(deadlines), 1, "the NS monitor's --timeout default was not found")
        workflow = (ROOT / ".github" / "workflows" / "deploy.yaml").read_text(encoding="utf-8")
        self.assertNotIn("--timeout", workflow, "the deploy workflow sets the NS monitor deadline itself: compare the MySQL delay with that")
        self.assertGreaterEqual(delay, deadlines[0])

    def test_the_packaged_mysql_chart_reads_the_delay_from_its_values(self):
        with tarfile.open(ROOT / "packages" / "oai-5g-basic-v2.2.tgz") as archive:
            template = archive.extractfile("oai-5g-basic/charts/mysql/templates/deployment.yaml").read().decode("utf-8")
            parent = yaml.safe_load(archive.extractfile("oai-5g-basic/Chart.yaml").read())
        self.assertIn("initialDelaySeconds: {{ .Values.livenessProbe.initialDelaySeconds }}", template)
        self.assertIn("mysql", [item.get("name") for item in parent.get("dependencies") or []])


@unittest.skipUnless(shutil.which("helm"), "helm is not installed")
class RenderTests(unittest.TestCase):
    def test_every_chart_renders_and_needs_only_objects_kubernetes_1_26_serves(self):
        packages = sorted((ROOT / "packages").glob("*.tgz"))
        self.assertTrue(packages)
        for package in packages:
            with self.subTest(package=package.name):
                done = subprocess.run(["helm", "template", "check", str(package), "--kube-version", "v1.26.0"],
                                      capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120)
                self.assertEqual(done.returncode, 0, done.stderr[-400:])
                documents = [item for item in yaml.safe_load_all(done.stdout) if item]
                self.assertTrue(documents, "the chart renders nothing")
                used = {(item.get("apiVersion"), item.get("kind")) for item in documents}
                self.assertEqual(sorted(used - SERVED_BY_1_26, key=str), [], "objects outside what microk8s 1.26 serves")


    def test_the_params_reach_the_rendered_mysql_probe(self):
        expected = kdu_values().get("mysql", {}).get("livenessProbe", {}).get("initialDelaySeconds")
        self.assertIsNotNone(expected, "params.yaml sets no mysql liveness delay")
        done = render_with_params()
        self.assertEqual(done.returncode, 0, done.stderr[-400:])
        probes = [container.get("livenessProbe") or {} for item in yaml.safe_load_all(done.stdout) if item and item.get("kind") == "Deployment"
                  for container in item["spec"]["template"]["spec"]["containers"] if container.get("image", "").startswith("docker.io/mysql")]
        self.assertEqual([probe.get("initialDelaySeconds") for probe in probes], [expected])

    def test_no_container_asks_the_registry_at_every_start(self):
        done = render_with_params()
        self.assertEqual(done.returncode, 0, done.stderr[-400:])
        containers = pod_containers(item for item in yaml.safe_load_all(done.stdout) if item)
        self.assertTrue(containers, "the chart starts no container")
        always = [container["image"] for container in containers
                  if (container.get("imagePullPolicy") or default_pull_policy(container["image"])) == "Always"]
        self.assertEqual(always, [])

    def test_images_txt_lists_every_image_the_chart_starts(self):
        done = render_with_params()
        self.assertEqual(done.returncode, 0, done.stderr[-400:])
        started = {qualified(image) for image in pod_images(item for item in yaml.safe_load_all(done.stdout) if item)}
        self.assertTrue(started, "the chart starts no container")
        self.assertEqual(image_list(), sorted(started))


if __name__ == "__main__":
    unittest.main()
