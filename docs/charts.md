# Charts

OSM installs the core from a Helm repository. Here the repository is the folder `packages/`: GitHub Pages serves it at `https://<owner>.github.io/<repository>/packages`, and `Deploy functions` registers that address in OSM under the name `oai`.

## Where the chart comes from

The chart is `oai-5g-basic`, the OAI 5G core network with its sub-charts inside the package: AMF, SMF, UPF, NRF, AUSF, UDM, UDR, LMF, a traffic server, an IMS and MySQL. The source is the official OAI chart repository, `https://github.com/openairinterface/orchestration`, directory `oai-5g-core`, at the commit pinned in `charts.json`. The package is built from that commit with the changes listed under `patches` in `charts.json` ([changes to the chart](#changes-to-the-chart)). `NOTICE` and `LICENSES/` carry the origin and the licenses.

The OSM package repository (`https://osm.etsi.org/gitlab/vnf-onboarding/osm-packages`) has OAI descriptors too, but not the chart: its OKA for the OAI core (branch `demoeucnc-2026`) takes the chart `oai-5g-core` v2.2.1 from `https://alesan121.github.io/free5gc-helm-repo/`, a personal Helm repository that neither OSM nor OAI publishes. A commit of the OAI repository can be pinned; that repository cannot.

The basic deployment needs no Multus, no storage class and no kernel module. Rendered for Kubernetes 1.26, the version P1 installs, it uses only Deployment, ConfigMap, Secret, Service and ServiceAccount, and a test keeps it so (it runs when `helm` is installed, as it is on the CI runners).

## Rebuild

Helm 3 and a clean checkout of the pinned commit are needed:

```bash
git clone https://github.com/openairinterface/orchestration.git
git -C orchestration checkout <commit from charts.json>
python3 -m scripts.odim_charts build --source orchestration
python3 -m unittest discover -s tests
```

`build` refuses a checkout at another commit or with changes, works on a copy, applies the patches to it, and replaces `packages/` only when every chart was built. `python3 -m scripts.odim_charts check` needs no Helm: it compares `packages/` with `index.yaml` and the pin, and checks that the package carries every patch.

To move to another upstream commit or change a patch, edit `charts.json`, rebuild, run the tests and commit the package with it. Run `OSM teardown` with `remove_catalogue` first: OSM keeps a descriptor and a Helm repository it already has.

## Changes to the chart

A patch replaces one text in one file below `directory`; `build` stops when the text is not there exactly once.

| File | Change | Why |
|---|---|---|
| `ims/templates/deployment.yaml` | `oaisoftwarealliance/ims:latest` becomes `ghcr.io/seltonlucas/oai-ims@sha256:54f6677d...` | Docker Hub publishes no version tag of this image, only `latest`, `noble` and `latest-arm-v2`, and the template sets no pull policy. With the tag `latest` Kubernetes asks the registry at every start of the pod, even on a VM whose image holds it; named by digest, it uses the copy on the VM (`IfNotPresent`). The image is a copy of the one `latest` pointed to when the OAI VM image was built ([the IMS copy](#the-ims-copy)). |

## The IMS copy

`ghcr.io/seltonlucas/oai-ims` holds an unchanged copy of `docker.io/oaisoftwarealliance/ims` as `latest` pointed to on 2025-12-15: OpenAirInterface's build of Asterisk 20.6.0 on Ubuntu 24.04, for amd64 and arm64. Its tag is `20.6.0-20251215` and its digest is the one Docker Hub gives, `sha256:54f6677da066128be3f2035a8c1a2e9a0439c8095f9a99199f72a3ebb05da0aa`. The copy keeps the image the chain ran available when OAI moves `latest` and removes the old image. The package is public, so neither the VM image build nor the cluster needs a credential to pull it.

The copy was made with [crane](https://github.com/google/go-containerregistry/blob/main/cmd/crane/README.md), logged in to ghcr.io with a token that has `write:packages`. The same commands make it again or check it; the second prints the digest above:

```
crane copy docker.io/oaisoftwarealliance/ims@sha256:54f6677da066128be3f2035a8c1a2e9a0439c8095f9a99199f72a3ebb05da0aa ghcr.io/seltonlucas/oai-ims:20.6.0-20251215
crane digest ghcr.io/seltonlucas/oai-ims:20.6.0-20251215
```

## Floating images

The chart pins the OAI functions to `v2.2.0`, MySQL to `9.0.1` and the UPF init container to `busybox:1.29`, and the patch above pins the IMS by digest. Two images are not pinned, so a VM that has to pull them can get a different image:

| Image | Where the tag is set | Pin it with |
|---|---|---|
| `oaisoftwarealliance/trf-gen-cn5g:latest` | chart values | `oai-traffic-server.nfimage.version` |
| `busybox:latest` (MySQL init container) | chart values | `mysql.busybox.tag` |

Chart values go under `additionalParamsForVnf` in the NS configuration; see `oai/oai-5g-basic/params.yaml`, which also gives MySQL time for its first start.

## Image list

`oai/oai-5g-basic/images.txt` lists every image the chart starts with `params.yaml`, fully qualified as containerd names them. A test keeps it equal to the rendered chart (it runs when `helm` is installed). The VM image build of `packer_free5gc` reads it (`preload_images_file`) to bake the images into MicroK8s, so the VM starts the core without pulling; in such an image the floating tags above run the digests recorded at build time.
