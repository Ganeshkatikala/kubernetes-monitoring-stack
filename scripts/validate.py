#!/usr/bin/env python3
"""Static validation for kubernetes-monitoring-stack.

No cluster required. Checks:
  1. Every .yaml/.yml file in the repo parses (multi-document aware).
  2. Every Kubernetes object has apiVersion, kind and metadata.name.
  3. Deployment selectors match their pod template labels; containers have
     pinned (non-:latest) images and resource requests/limits.
  4. Service selectors match a Deployment's pod labels in this repo, and
     Service ports/targetPorts are present.
  5. The embedded prometheus.yml parses, has scrape_configs (including the
     blackbox job for cloud-task-api) and rule_files; the embedded
     alerts.yml parses and contains the expected alert names.
  6. The Grafana dashboard JSON is valid JSON with panels, and the
     provisioned datasource points at the Prometheus Service.
  7. kustomization.yaml only references files that exist.
  8. No hardcoded Grafana admin password in the manifests.

Exit code 0 = all checks passed, 1 = at least one failure.
Requires PyYAML:  pip install pyyaml
"""

import json
import sys
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover
    print("FAIL: PyYAML is not installed (pip install pyyaml)")
    sys.exit(1)

ROOT = Path(__file__).resolve().parent.parent
EXPECTED_ALERTS = {
    "TargetDown",
    "CloudTaskApiProbeFailed",
    "PodCrashLooping",
    "HighRestarts",
    "DeploymentReplicasMismatch",
}
EXPECTED_JOBS = {
    "prometheus",
    "kube-state-metrics",
    "blackbox-cloud-task-api",
    "kubernetes-pods",
    "kubernetes-services",
    "kubernetes-nodes-cadvisor",
}

errors: list[str] = []
checks = 0


def check(condition: bool, message: str) -> None:
    global checks
    checks += 1
    if not condition:
        errors.append(message)


def load_yaml_file(path: Path):
    try:
        docs = list(yaml.safe_load_all(path.read_text()))
    except yaml.YAMLError as exc:
        errors.append(f"{path.relative_to(ROOT)}: YAML parse error: {exc}")
        return []
    return [d for d in docs if d is not None]


def main() -> int:
    yaml_files = sorted(
        p for p in ROOT.rglob("*") if p.suffix in (".yaml", ".yml") and ".git" not in p.parts
    )
    check(bool(yaml_files), "no YAML files found")

    objects = []  # (path, doc)
    for path in yaml_files:
        for doc in load_yaml_file(path):
            objects.append((path, doc))

    deployments = {}
    services = []
    configmaps = {}

    for path, doc in objects:
        rel = path.relative_to(ROOT)
        if not isinstance(doc, dict):
            continue
        # GitHub Actions workflow / kustomization are not k8s objects.
        if ".github" in path.parts or path.name == "kustomization.yaml":
            continue
        check(bool(doc.get("apiVersion")), f"{rel}: missing apiVersion")
        check(bool(doc.get("kind")), f"{rel}: missing kind")
        name = (doc.get("metadata") or {}).get("name")
        check(bool(name), f"{rel}: {doc.get('kind')} missing metadata.name")
        kind = doc.get("kind")
        if kind == "Deployment":
            deployments[name] = (path, doc)
        elif kind == "Service":
            services.append((path, doc))
        elif kind == "ConfigMap":
            configmaps[name] = doc

    # --- Deployments -------------------------------------------------------
    pod_label_sets = []
    for name, (path, dep) in deployments.items():
        rel = path.relative_to(ROOT)
        spec = dep.get("spec") or {}
        selector = (spec.get("selector") or {}).get("matchLabels") or {}
        template_labels = ((spec.get("template") or {}).get("metadata") or {}).get("labels") or {}
        check(bool(selector), f"{rel}: Deployment {name} has no selector.matchLabels")
        check(
            all(template_labels.get(k) == v for k, v in selector.items()),
            f"{rel}: Deployment {name} selector {selector} not in pod labels {template_labels}",
        )
        pod_label_sets.append(template_labels)
        containers = ((spec.get("template") or {}).get("spec") or {}).get("containers") or []
        check(bool(containers), f"{rel}: Deployment {name} has no containers")
        for container in containers:
            image = container.get("image", "")
            check(":" in image and not image.endswith(":latest"),
                  f"{rel}: {name}/{container.get('name')} image not pinned: {image!r}")
            resources = container.get("resources") or {}
            check(bool(resources.get("requests")) and bool(resources.get("limits")),
                  f"{rel}: {name}/{container.get('name')} missing resource requests/limits")

    # --- Services ----------------------------------------------------------
    for path, svc in services:
        rel = path.relative_to(ROOT)
        name = (svc.get("metadata") or {}).get("name")
        spec = svc.get("spec") or {}
        selector = spec.get("selector") or {}
        check(bool(selector), f"{rel}: Service {name} has no selector")
        check(
            any(all(labels.get(k) == v for k, v in selector.items()) for labels in pod_label_sets),
            f"{rel}: Service {name} selector {selector} matches no Deployment pod labels",
        )
        ports = spec.get("ports") or []
        check(bool(ports), f"{rel}: Service {name} has no ports")
        for port in ports:
            check("port" in port and "targetPort" in port,
                  f"{rel}: Service {name} port entry missing port/targetPort: {port}")

    # --- Embedded Prometheus config + alert rules --------------------------
    prom_cm = configmaps.get("prometheus-config") or {}
    prom_yml = (prom_cm.get("data") or {}).get("prometheus.yml", "")
    check(bool(prom_yml), "prometheus-config ConfigMap missing prometheus.yml")
    if prom_yml:
        prom = yaml.safe_load(prom_yml)
        jobs = {j.get("job_name") for j in prom.get("scrape_configs") or []}
        check(EXPECTED_JOBS <= jobs,
              f"prometheus.yml missing scrape jobs: {sorted(EXPECTED_JOBS - jobs)}")
        check(bool(prom.get("rule_files")), "prometheus.yml has no rule_files")
        # Honesty check: cloud-task-api has no /metrics endpoint, so the
        # active config must probe /health + /ready, not scrape /metrics.
        check("cloud-task-api.default.svc.cluster.local/health" in prom_yml,
              "prometheus.yml does not probe cloud-task-api /health")
        check("cloud-task-api.default.svc.cluster.local/ready" in prom_yml,
              "prometheus.yml does not probe cloud-task-api /ready")

    rules_cm = configmaps.get("prometheus-rules") or {}
    alerts_yml = (rules_cm.get("data") or {}).get("alerts.yml", "")
    check(bool(alerts_yml), "prometheus-rules ConfigMap missing alerts.yml")
    if alerts_yml:
        rules = yaml.safe_load(alerts_yml)
        alert_names = {
            rule.get("alert")
            for group in rules.get("groups") or []
            for rule in group.get("rules") or []
        }
        check(EXPECTED_ALERTS <= alert_names,
              f"alerts.yml missing alerts: {sorted(EXPECTED_ALERTS - alert_names)}")
        for group in rules.get("groups") or []:
            for rule in group.get("rules") or []:
                check(bool(rule.get("expr")), f"alert {rule.get('alert')} has no expr")

    # --- Grafana provisioning + dashboard ----------------------------------
    ds_cm = configmaps.get("grafana-datasources") or {}
    ds_yml = (ds_cm.get("data") or {}).get("prometheus.yaml", "")
    check("prometheus.monitoring.svc.cluster.local:9090" in ds_yml,
          "Grafana datasource does not point at the Prometheus Service")

    dashboard_files = sorted((ROOT / "grafana" / "dashboards").glob("*.json"))
    check(bool(dashboard_files), "no dashboard JSON files in grafana/dashboards/")
    for path in dashboard_files:
        try:
            dashboard = json.loads(path.read_text())
        except json.JSONDecodeError as exc:
            errors.append(f"{path.relative_to(ROOT)}: invalid JSON: {exc}")
            continue
        check(bool(dashboard.get("title")), f"{path.name}: dashboard missing title")
        panels = dashboard.get("panels") or []
        check(len(panels) >= 5, f"{path.name}: expected >=5 panels, found {len(panels)}")
        for panel in panels:
            check(bool(panel.get("title")) and bool(panel.get("targets")),
                  f"{path.name}: panel {panel.get('id')} missing title/targets")

    # --- Kustomization references ------------------------------------------
    kustomization = yaml.safe_load((ROOT / "kustomization.yaml").read_text())
    for resource in kustomization.get("resources") or []:
        check((ROOT / resource).is_file(), f"kustomization resource missing: {resource}")
    for generator in kustomization.get("configMapGenerator") or []:
        for file_entry in generator.get("files") or []:
            check((ROOT / file_entry).is_file(),
                  f"kustomization configMapGenerator file missing: {file_entry}")

    # --- No hardcoded Grafana password --------------------------------------
    grafana_dep = deployments.get("grafana", (None, {}))[1]
    containers = (((grafana_dep.get("spec") or {}).get("template") or {}).get("spec") or {}).get("containers") or []
    for container in containers:
        for env in container.get("env") or []:
            if env.get("name") == "GF_SECURITY_ADMIN_PASSWORD":
                check("value" not in env and "secretKeyRef" in str(env.get("valueFrom")),
                      "Grafana admin password must come from a Secret, not a literal value")

    if errors:
        print(f"FAILED: {len(errors)} problem(s) across {checks} checks:")
        for error in errors:
            print(f"  - {error}")
        return 1
    print(f"OK: {checks} checks passed "
          f"({len(yaml_files)} YAML files, {len(deployments)} Deployments, "
          f"{len(services)} Services, {len(dashboard_files)} dashboard(s)).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
