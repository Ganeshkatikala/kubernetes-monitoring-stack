# Kubernetes Monitoring Stack

Prometheus + Grafana monitoring for a Kubernetes cluster, built to watch the
sibling [cloud-task-api](../cloud-task-api) project: plain Kubernetes
manifests (no Helm), least-privilege RBAC, provisioned Grafana datasource and
dashboard, and alert rules — applied with Kustomize.

> **Status: not deployed.** This project was built and statically validated
> locally (`scripts/validate.py`, see [Validation](#validation)). It has not
> yet been applied to a live cluster, so there are no screenshots or usage
> metrics to show — the steps below are the procedure to run it on a local
> kind/minikube cluster, and screenshots will be added after that first run
> (see [Screenshots](#screenshots)).

## Architecture

```mermaid
flowchart LR
    subgraph default["namespace: default"]
        API[cloud-task-api<br/>Express :3000<br/>GET /health, GET /ready]
        APISVC[Service cloud-task-api<br/>:80]
        APISVC --> API
    end

    subgraph monitoring["namespace: monitoring"]
        BB[blackbox-exporter :9115]
        KSM[kube-state-metrics :8080]
        PROM[Prometheus :9090<br/>7d retention, emptyDir]
        GRAF[Grafana :3000<br/>provisioned datasource + dashboard]
        PROM -->|scrape /probe| BB
        PROM -->|scrape| KSM
        GRAF -->|PromQL| PROM
    end

    BB -->|HTTP probe /health + /ready| APISVC
    KSM -->|list/watch objects| K8S[(Kubernetes API)]
    PROM -->|service discovery +<br/>cAdvisor via kubelet proxy| K8S
    USER[You] -->|kubectl port-forward| GRAF
    USER -->|kubectl port-forward| PROM
```

### How cloud-task-api is monitored (honest version)

`cloud-task-api` exposes `GET /health` and `GET /ready` but **does not expose
a Prometheus `/metrics` endpoint**, so Prometheus cannot scrape application
metrics from it yet. Instead:

- **blackbox-exporter** probes `http://cloud-task-api.default.svc.cluster.local/health`
  and `.../ready` (the app's Service is in the `default` namespace — its
  manifests set no namespace — port 80 → container 3000), and Prometheus
  scrapes the probe results (`probe_success`, `probe_duration_seconds`).
- **kube-state-metrics** provides Kubernetes object state for the app and
  everything else: pod restarts, CrashLoopBackOff, deployment replicas.
- **cAdvisor via the kubelet proxy** (`kubernetes-nodes-cadvisor` job)
  provides container CPU/memory usage.
- Annotation-based discovery jobs (`kubernetes-pods`, `kubernetes-services`)
  scrape anything annotated `prometheus.io/scrape: "true"`.

Adding a real `/metrics` endpoint to cloud-task-api (e.g. with `prom-client`)
and scraping it directly is the top roadmap item; the scrape job for it is
already sketched, commented out, in `prometheus/configmap.yaml`.

## What's in here

| Path | Contents |
|---|---|
| `namespace.yaml` | `monitoring` namespace |
| `prometheus/` | ServiceAccount + read-only ClusterRole/Binding, `prometheus.yml` ConfigMap, alert-rules ConfigMap, Deployment, ClusterIP Service |
| `blackbox-exporter/` | HTTP probe config, Deployment, Service |
| `kube-state-metrics/` | Trimmed read-only RBAC (no Secrets access), Deployment, Service |
| `grafana/` | Deployment, Service, provisioned Prometheus datasource + dashboard provider ConfigMaps |
| `grafana/dashboards/kubernetes-overview.json` | Provisioned dashboard (10 panels) |
| `kustomization.yaml` | Ties it together; generates the dashboard ConfigMap from the JSON file |
| `scripts/validate.py` | Static validation (YAML, selectors, embedded configs, dashboard JSON) |
| `.github/workflows/ci.yml` | Runs `validate.py` on push/PR |

Design choices worth noting:

- **Least-privilege RBAC.** Prometheus can only `get/list/watch` nodes,
  services, endpoints and pods (plus `nodes/proxy`/`nodes/metrics` for
  cAdvisor). kube-state-metrics only `list/watch`es the object types the
  dashboard/alerts use and has no access to Secrets. Neither can write
  anything.
- **Nothing is exposed publicly.** Prometheus and Grafana are ClusterIP-only;
  you reach them with `kubectl port-forward`. Prometheus has no built-in
  auth, so it should never be put on a public LoadBalancer as-is.
- **No password in the repo.** Grafana's admin password comes from a
  `grafana-admin` Secret you create yourself (step 3 below); anonymous access
  and sign-up are disabled.
- **Pinned images, resource requests/limits, probes, non-root security
  contexts** on every workload.
- **Ephemeral storage.** Prometheus (7-day retention) and Grafana use
  `emptyDir`, so history/state is lost when a pod restarts. Fine for a local
  demo; use PVCs for anything real (roadmap).

## Run it locally (kind or minikube)

Prerequisites: `kubectl`, plus [kind](https://kind.sigs.k8s.io/) or
[minikube](https://minikube.sigs.k8s.io/), and the sibling `cloud-task-api`
image available to the cluster.

```bash
# 1. Start a local cluster (kind example)
kind create cluster --name monitoring-demo
#    …or: minikube start

# 2. Deploy the target app (from ../cloud-task-api)
cd ../cloud-task-api
docker build -t cloud-task-api:latest .
kind load docker-image cloud-task-api:latest --name monitoring-demo
#    minikube alternative: minikube image load cloud-task-api:latest
kubectl apply -f k8s/configmap.yaml -f k8s/deployment.yaml -f k8s/service.yaml
kubectl get pods -l app=cloud-task-api   # wait for 2/2 Running
cd ../kubernetes-monitoring-stack

# 3. Create the Grafana admin Secret (choose your own password;
#    it is never committed to this repo)
kubectl create namespace monitoring --dry-run=client -o yaml | kubectl apply -f -
kubectl -n monitoring create secret generic grafana-admin \
  --from-literal=admin-password='<choose-a-password>'

# 4. Apply the whole stack
kubectl apply -k .
kubectl -n monitoring get pods,svc   # wait for all pods Running
```

Note: the app's Service is type `LoadBalancer`, which stays `<pending>` on a
local cluster without a cloud provider — that's fine, blackbox-exporter uses
the in-cluster DNS name, not the external IP.

### Access Prometheus and Grafana

```bash
# Grafana → http://localhost:3000  (login: admin / the password from step 3)
kubectl -n monitoring port-forward svc/grafana 3000:3000

# Prometheus → http://localhost:9090  (check Status → Targets, and /alerts)
kubectl -n monitoring port-forward svc/prometheus 9090:9090
```

In Grafana, open **Dashboards → Kubernetes → Kubernetes Monitoring Stack —
Overview**. Panels: targets up/down, cloud-task-api probe success and
duration, up by scrape job, pod restarts (15m), CrashLoopBackOff pods,
deployment desired vs available replicas, container CPU and memory. The
CPU/memory panels depend on the `kubernetes-nodes-cadvisor` job; on clusters
that block kubelet-proxy scraping they will be empty (check Prometheus
**Status → Targets** to see which jobs are up).

Try breaking something to see an alert fire, e.g.
`kubectl scale deployment cloud-task-api --replicas=0` and watch
`CloudTaskApiProbeFailed` go pending → firing in Prometheus `/alerts`, then
scale back to 2.

### Tear down

```bash
kubectl delete -k .
kubectl -n monitoring delete secret grafana-admin
kind delete cluster --name monitoring-demo   # or: minikube delete
```

## Alerts

Defined in `prometheus/rules-configmap.yaml`. **There is no Alertmanager in
this stack yet**, so firing alerts are visible in the Prometheus UI only —
they are not emailed/messaged anywhere. Routing them is on the roadmap.

| Alert | Fires when | Why it matters |
|---|---|---|
| `TargetDown` | `up == 0` for 2m | Prometheus can't scrape a target (itself, kube-state-metrics, blackbox, an annotated pod/service, cAdvisor) |
| `CloudTaskApiProbeFailed` | `probe_success == 0` for 1m | blackbox-exporter can't get HTTP 2xx from cloud-task-api `/health` or `/ready` — the app-availability signal until it has `/metrics` |
| `PodCrashLooping` | container waiting reason `CrashLoopBackOff` for 1m | A container keeps crashing on startup |
| `HighRestarts` | >3 restarts in 15m | Instability even if the pod is currently up |
| `DeploymentReplicasMismatch` | desired ≠ available replicas for 5m | A rollout is stuck or pods can't schedule/run |

## Validation

Static checks only — no cluster needed:

```bash
pip install pyyaml
python3 scripts/validate.py
```

This parses every YAML file, checks required Kubernetes fields, Deployment
selectors against pod labels, Service selectors/ports, pinned images and
resource limits, the embedded `prometheus.yml` (scrape jobs, blackbox targets)
and alert rules, the Grafana dashboard JSON, kustomization file references,
and that no Grafana password is hardcoded. GitHub Actions runs the same script
on every push/PR (`.github/workflows/ci.yml`). It does **not** replace
`kubectl apply --dry-run=server` / kubeconform against a real cluster schema,
which hasn't been run yet because the stack hasn't been deployed.

## Screenshots

<!-- TODO: add after the first local kind/minikube run, e.g.
![Grafana dashboard](docs/screenshots/grafana-overview.png)
![Prometheus targets](docs/screenshots/prometheus-targets.png)
![Firing alert](docs/screenshots/prometheus-alerts.png)
-->
_Placeholder — screenshots of the Grafana dashboard, Prometheus targets page
and a firing alert will be added here after the first local deployment._

## Roadmap

- Add a real `/metrics` endpoint to cloud-task-api (`prom-client`: HTTP
  request count/duration, Node.js runtime metrics) and enable the commented
  direct scrape job; keep blackbox as an availability check.
- Add Alertmanager with a real receiver (email/Slack) so alerts leave the
  Prometheus UI.
- Replace `emptyDir` with PersistentVolumeClaims for Prometheus and Grafana.
- Add node-exporter for node-level CPU/memory/disk/network metrics.
- Ingress with TLS + authentication if Grafana ever needs to be reachable
  beyond `port-forward`.
- Optionally package as a Helm chart / deploy to EKS and add screenshots.

## Author

Ganesh Katikala — MSc Cloud Computing, University of East London (expected
Jan 2027).
