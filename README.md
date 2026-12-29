# OAI 5G core on OSM

This repository deploys the OpenAirInterface (OAI) 5G core through OSM onto a ready Kubernetes cluster and tears the deployment down again. It is a core repository in the sense of P1 (`<owner>/terraform-libvirt-selton-vim-on-demand`): its workflows take the same inputs as the free5GC repository, so P1 can hand a cluster to either core. It holds the OSM descriptors, the Helm chart package and three workflows. Start it by hand, or let P1 start it with `core=oai`.

## Flow

```mermaid
flowchart LR
    p1["P1: ODIM VIM provisioning"] -->|"dispatch after the readiness gate"| deploy["Deploy functions"]
    deploy --> gate["Readiness gate again"]
    gate --> onboard["Onboard Helm repository and descriptors"]
    onboard --> register["Register the VIM and the cluster"]
    register --> ns["Create the network service"]
    ns --> monitor["Monitor NS readiness"]
    monitor --> teardown["OSM teardown"]
```

## Quick start

1. Enable GitHub Pages for this repository (branch `main`, folder `/`). It serves `packages/` as the Helm repository `oai` ([charts](docs/charts.md)).
2. Set the repository secrets and variables ([secrets and variables](docs/deploy.md#secrets-and-variables)).
3. Start `Deploy functions`, or let P1 start it with `core=oai` ([hand over from P1](docs/deploy.md#hand-over-from-p1)).
4. Follow the run: the readiness gate, the OSM steps and the NS monitor ([stages](docs/deploy.md#stages)).
5. Read the artifact `readiness-<run id>-<attempt>`.
6. Run `OSM teardown` when the experiment is over ([teardown](docs/teardown.md)).

## Documentation

| Document | Workflow | Read it when |
|---|---|---|
| [Deploy](docs/deploy.md) | `Deploy functions` | You configure, run or debug a deployment. |
| [Teardown](docs/teardown.md) | `OSM teardown` | You remove an experiment from OSM. |
| [Charts](docs/charts.md) | | You rebuild or change the Helm package. |

The terms P1, core, group, VIM, NS and gate are defined in the glossary of the P1 README.

## Repository map and checks

| Path | Content |
|---|---|
| `.github/workflows/` | `Deploy functions`, `OSM teardown` and `ODIM guard offline tests`. |
| `oai/` | VNFD, NSD and NS parameters. `oai/oai-5g-basic/` is the network service the workflow onboards. |
| `packages/` | The Helm package of the OAI core and `index.yaml`. GitHub Pages serves them as the Helm repository `oai`. |
| `charts.json` | The upstream chart repository, the commit the package was built from and the changes made to it. |
| `scripts/` | The tools the workflows call, run as `python3 -m scripts.<name>`. `odim_charts` builds `packages/`. The others are the OSM tooling of the free5GC repository (commit 8a90b6a), which does not know the core; the default NS name is the one change. |
| `tests/` | The offline tests. |
| `NOTICE`, `LICENSES/` | The origin and the licenses of the packaged charts. |

`python3 -m unittest discover -s tests` runs the offline suite: no network, no OSM. CI runs it on every pull request and push to `main`. A finished deployment proves the OSM lifecycle completed. It does not prove UE registration, a PDU session or traffic. The RAN and UE charts of the upstream repository (`oai-5g-ran`) are not part of this repository yet.
