from functools import lru_cache
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import yaml


ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("validate_profile", ROOT / "clusters/validate-profile.py")
validator = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(validator)


@lru_cache(maxsize=None)
def render(path):
    result = subprocess.run(
        ["kubectl", "kustomize", str(ROOT / path)],
        check=True, text=True, capture_output=True, timeout=300,
    )
    return list(yaml.safe_load_all(result.stdout))


def applications(path):
    return {item["metadata"]["name"]: item for item in render(path) if item["kind"] == "Application"}


@unittest.skipUnless(shutil.which("kubectl"), "kubectl is required for Kustomize rendering")
class ProfileTests(unittest.TestCase):
    def test_existing_entrypoints_and_kind_preserve_all_addons(self):
        expected = {
            "cert-manager", "trust-manager", "kubescape", "metrics-server", "metallb",
            "nginx-gateway", "platform-routes", "kyverno", "policy-reporter",
            "external-secrets", "kube-prometheus-stack", "loki",
            "inspektor-gadget", "metallb-config",
        }
        for name in ("management", "dev", "staging", "prod"):
            with self.subTest(name=name):
                self.assertEqual(set(applications(f"platform-overlays/{name}")), expected)
        self.assertEqual(set(applications("platform-overlays/management-kind")), expected | {"alloy"})

    def test_k3s_keeps_all_addons_and_adds_collector_and_gpu(self):
        legacy = applications("platform-overlays/management")
        k3s = applications("platform-overlays/management-k3s")
        self.assertEqual(set(k3s), set(legacy) | {
            "alloy", "node-feature-discovery", "intel-gpu-plugin",
        })
        self.assertEqual(k3s["loki"]["spec"]["source"]["helm"]["values"],
                         legacy["loki"]["spec"]["source"]["helm"]["values"])
        self.assertEqual(k3s["kube-prometheus-stack"]["spec"]["source"]["helm"]["values"],
                         legacy["kube-prometheus-stack"]["spec"]["source"]["helm"]["values"])

    def test_k3s_runtime_and_metrics_settings(self):
        apps = applications("platform-overlays/management-k3s")
        metrics = apps["metrics-server"]["spec"]["source"]["helm"]["parameters"]
        self.assertNotIn("--kubelet-insecure-tls", {item["value"] for item in metrics})
        gadget = apps["inspektor-gadget"]["spec"]["source"]["helm"]["parameters"]
        self.assertIn({"name": "config.containerdSocketPath",
                       "value": "/run/k3s/containerd/containerd.sock"}, gadget)
        params = apps["kubescape"]["spec"]["source"]["helm"]["parameters"]
        self.assertIn({"name": "clusterName", "value": "management-k3s"}, params)

    def test_gadget_namespace_matches_headlamp_plugin(self):
        for cluster in ("management", "management-kind", "management-k3s", "dev", "staging", "prod"):
            with self.subTest(cluster=cluster):
                app = applications(f"platform-overlays/{cluster}")["inspektor-gadget"]
                self.assertEqual(app["spec"]["destination"]["namespace"], "gadget")
                self.assertIn("CreateNamespace=true", app["spec"]["syncPolicy"]["syncOptions"])
                values = yaml.safe_load(app["spec"]["source"]["helm"]["values"])
                self.assertEqual(values["config"]["gadgetConfigMaps"][0]["imageName"],
                                 "ghcr.io/inspektor-gadget/gadget/trace_open:v0.57.0")

    def test_gpu_applications_are_k3s_only_and_ordered(self):
        names = {"node-feature-discovery", "intel-gpu-plugin"}
        for cluster in ("management", "management-kind", "dev", "staging", "prod"):
            with self.subTest(cluster=cluster):
                self.assertTrue(names.isdisjoint(applications(f"platform-overlays/{cluster}")))
        apps = applications("platform-overlays/management-k3s")
        nfd, gpu = (apps[name] for name in ("node-feature-discovery", "intel-gpu-plugin"))
        self.assertLess(int(nfd["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"]),
                        int(gpu["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"]))
        for app, namespace in ((nfd, "node-feature-discovery"), (gpu, "intel-device-plugins")):
            self.assertEqual(app["spec"]["project"], "platform-admins")
            self.assertEqual(app["spec"]["destination"], {
                "server": "https://kubernetes.default.svc", "namespace": namespace,
            })
            self.assertEqual(app["spec"]["syncPolicy"]["automated"], {"prune": True, "selfHeal": True})
        source = nfd["spec"]["source"]
        self.assertEqual(source["repoURL"], "https://github.com/kubernetes-sigs/node-feature-discovery.git")
        self.assertEqual(source["targetRevision"], "v0.20.1")
        self.assertEqual(source["path"], "deployment/helm/node-feature-discovery")
        project = yaml.safe_load((ROOT / "projects/platform.yaml").read_text())
        self.assertIn(source["repoURL"], project["spec"]["sourceRepos"])
        self.assertIn(gpu["spec"]["source"]["repoURL"], project["spec"]["sourceRepos"])
        self.assertEqual(gpu["spec"]["source"]["path"], "platform/intel-gpu-plugin/resources")
        values = yaml.safe_load(source["helm"]["values"])
        self.assertEqual(values["master"]["extraLabelNs"], ["intel.feature.node.kubernetes.io"])
        self.assertFalse(values["master"]["enableTaints"])
        self.assertFalse(values["topologyUpdater"]["enable"])
        self.assertFalse(values["postDeleteCleanup"])
        self.assertEqual(values["worker"]["config"]["core"], {
            "featureSources": ["pci", "kernel"], "labelSources": [],
        })
        self.assertEqual(values["worker"]["config"]["sources"]["pci"]["deviceClassWhitelist"], ["03"])

    def test_gpu_rule_matches_only_intel_display_with_enabled_driver(self):
        rule = yaml.safe_load((ROOT / "platform/intel-gpu-plugin/resources/node-feature-rule.yaml").read_text())
        self.assertEqual(rule["kind"], "NodeFeatureRule")
        self.assertEqual(rule["apiVersion"], "nfd.k8s-sigs.io/v1alpha1")
        self.assertEqual(len(rule["spec"]["rules"]), 1)
        gpu = rule["spec"]["rules"][0]
        self.assertEqual(gpu["labels"], {"intel.feature.node.kubernetes.io/gpu": "true"})
        self.assertEqual(gpu["matchFeatures"], [
            {"feature": "pci.device", "matchExpressions": {
                "vendor": {"op": "In", "value": ["8086"]},
                "class": {"op": "In", "value": ["0300", "0380"]},
            }},
            {"feature": "kernel.enabledmodule", "matchName": {"op": "In", "value": ["i915", "xe"]}},
        ])
        pci, kernel = gpu["matchFeatures"]
        for vendor, pci_class, modules, expected in (
            ("8086", "0300", {"i915"}, True),
            ("8086", "0380", {"xe"}, True),
            ("10de", "0300", {"i915"}, False),
            ("8086", "0200", {"i915"}, False),
            ("8086", "0300", set(), False),
            ("8086", "0300", {"nouveau"}, False),
        ):
            with self.subTest(vendor=vendor, pci_class=pci_class, modules=modules):
                fields = {"vendor": vendor, "class": pci_class}
                matches = (all(fields[key] in condition["value"]
                               for key, condition in pci["matchExpressions"].items())
                           and bool(modules.intersection(kernel["matchName"]["value"])))
                self.assertEqual(matches, expected)

    def test_gpu_daemonset_uses_nfd_and_exclusive_allocation(self):
        resources = render("platform/intel-gpu-plugin/resources")
        self.assertEqual({item["kind"] for item in resources}, {"NodeFeatureRule", "DaemonSet"})
        ds = next(item for item in resources if item["kind"] == "DaemonSet")
        rule = next(item for item in resources if item["kind"] == "NodeFeatureRule")
        self.assertNotIn("namespace", rule["metadata"])
        self.assertLess(int(rule["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"]),
                        int(ds["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"]))
        self.assertEqual(ds["metadata"]["namespace"], "intel-device-plugins")
        pod = ds["spec"]["template"]["spec"]
        self.assertEqual(pod["nodeSelector"], {
            "kubernetes.io/arch": "amd64", "kubernetes.io/os": "linux",
            "intel.feature.node.kubernetes.io/gpu": "true",
        })
        self.assertFalse(pod["automountServiceAccountToken"])
        self.assertFalse(pod.get("initContainers"))
        self.assertEqual(len(pod["containers"]), 1)
        container = pod["containers"][0]
        self.assertEqual(container["args"], ["-shared-dev-num=1", "-v=2"])
        self.assertEqual(container["image"], "intel/intel-gpu-plugin:0.37.1@sha256:"
                         "004641b2547d58f1eadce58473fa160ad71377de1eb588cf1f82832387bf3e33")
        security = container["securityContext"]
        self.assertFalse(security.get("privileged", False))
        self.assertFalse(security["allowPrivilegeEscalation"])
        self.assertTrue(security["readOnlyRootFilesystem"])
        self.assertEqual(security["capabilities"]["drop"], ["ALL"])
        self.assertEqual(security["seccompProfile"], {"type": "RuntimeDefault"})
        self.assertNotIn("appArmorProfile", security)
        self.assertEqual(container["resources"], {
            "requests": {"memory": "45Mi", "cpu": "40m"},
            "limits": {"memory": "115Mi", "cpu": "100m"},
        })
        mounts = {item["name"]: item for item in container["volumeMounts"]}
        volumes = {item["name"]: item["hostPath"] for item in pod["volumes"]}
        for name, path in (("devfs", "/dev/dri"), ("sysfsdrm", "/sys/class/drm"),
                           ("kubeletsockets", "/var/lib/kubelet/device-plugins")):
            self.assertEqual(volumes[name], {"path": path, "type": "Directory"})
            self.assertEqual(mounts[name]["mountPath"], path)
        self.assertTrue(mounts["devfs"]["readOnly"])
        self.assertTrue(mounts["sysfsdrm"]["readOnly"])
        self.assertEqual(volumes["cdipath"], {"path": "/var/run/cdi", "type": "DirectoryOrCreate"})

    def test_postgresql_apparmor_exception_is_k3s_only(self):
        parameter = "reports-server.postgresql.primary.containerSecurityContext.appArmorProfile.type"
        for cluster in ("management-k3s", "management-kind", "management"):
            with self.subTest(cluster=cluster):
                params = applications(f"platform-overlays/{cluster}")["kyverno"]["spec"]["source"]["helm"]["parameters"]
                overrides = [item["value"] for item in params if item["name"] == parameter]
                self.assertEqual(overrides, ["Unconfined"] if cluster == "management-k3s" else [])
                self.assertIn({"name": "reportsServer.enabled", "value": "true"}, params)

    def test_k3s_routes_have_ip_and_dns_certificates(self):
        resources = render("platform/routes/management-k3s")
        gateway = next(item for item in resources if item["kind"] == "Gateway")
        self.assertEqual(gateway["spec"]["listeners"][0]["protocol"], "HTTPS")
        self.assertNotIn("hostname", gateway["spec"]["listeners"][0])
        for route in (item for item in resources if item["kind"] == "HTTPRoute"):
            self.assertNotIn("hostnames", route["spec"])
            self.assertEqual(route["spec"]["parentRefs"][0]["sectionName"], "https")
        certificates = {item["metadata"]["name"]: item["spec"]
                        for item in resources if item["kind"] == "Certificate"}
        self.assertIn("ipAddresses", certificates["platform-tls"])
        self.assertIn("dnsNames", certificates["platform-tls"])
        self.assertEqual(certificates["argocd-server-tls"]["secretName"], "argocd-server-tls")

    def test_routes_exclude_headlamp_and_keep_other_uis(self):
        expected = {("monitoring", "grafana"), ("kyverno", "policy-reporter"),
                    ("monitoring", "platform-root-redirect")}
        for profile in ("base", "management", "dev", "staging", "prod", "management-k3s"):
            with self.subTest(profile=profile):
                routes = {(item["metadata"]["namespace"], item["metadata"]["name"])
                          for item in render(f"platform/routes/{profile}")
                          if item["kind"] == "HTTPRoute"}
                self.assertEqual(routes, expected)

    def test_cluster_bootstrap_selects_exact_profile(self):
        for cluster in ("management-kind", "management-k3s"):
            apps = applications(f"bootstrap/apps/{cluster}")
            self.assertEqual(apps["platform"]["spec"]["source"]["path"],
                             f"platform-overlays/{cluster}")

    def test_unconfigured_k3s_is_blocked(self):
        with self.assertRaisesRegex(ValueError, "Unconfigured deployment input"):
            validator.validate("management-k3s")

    def test_all_helm_parameter_values_are_strings(self):
        for app in applications("platform-overlays/management-k3s").values():
            for parameter in app["spec"]["source"].get("helm", {}).get("parameters", []):
                self.assertIsInstance(parameter["value"], str)


class ConfigurationValidationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        directory = self.root / "clusters/example"
        directory.mkdir(parents=True)
        self.settings = {
            "context": "example", "profile": "k3s-lan", "nodeAddress": "192.168.10.20",
            "gatewayAddress": "192.168.10.30", "pool": "192.168.10.30-192.168.10.39",
            "platformFqdn": "platform.home.arpa", "argocdFqdn": "argocd.home.arpa",
        }
        self.path = directory / "settings.json"
        self.platform = [{"kind": "Application", "metadata": {"name": "nginx-gateway"},
                          "spec": {"source": {"helm": {"parameters": [
                              {"name": "nginx.service.loadBalancerIP", "value": "192.168.10.30"},
                          ]}}}}]
        self.pools = [{"kind": "IPAddressPool", "spec": {"addresses": [self.settings["pool"]]}}]
        self.routes = [
            {"kind": "Certificate", "metadata": {"name": name},
             "spec": {"dnsNames": [self.settings[dns]], "ipAddresses": [self.settings[ip]]}}
            for name, dns, ip in (
                ("platform-tls", "platformFqdn", "gatewayAddress"),
                ("argocd-server-tls", "argocdFqdn", "nodeAddress"),
            )
        ]

    def validate(self):
        self.path.write_text(json.dumps(self.settings))
        with patch.object(validator, "ROOT", self.root), patch.object(
            validator, "render", side_effect=[self.platform, self.pools, self.routes],
        ):
            validator.validate("example")

    def test_matching_configuration(self):
        self.validate()

    def test_pool_excludes_node(self):
        self.settings["nodeAddress"] = "192.168.10.31"
        with self.assertRaisesRegex(ValueError, "exclude the node"):
            self.validate()

    def test_mismatched_pool_or_certificate_is_rejected(self):
        self.pools[0]["spec"]["addresses"] = ["192.168.10.40-192.168.10.49"]
        with self.assertRaisesRegex(ValueError, "pool does not match"):
            self.validate()
        self.pools[0]["spec"]["addresses"] = [self.settings["pool"]]
        self.routes[0]["spec"]["dnsNames"] = ["wrong.home.arpa"]
        with self.assertRaisesRegex(ValueError, "SANs do not match"):
            self.validate()


@unittest.skipUnless(os.environ.get("RUN_HELM_TESTS") == "1", "Set RUN_HELM_TESTS=1 to fetch and render pinned charts")
class PinnedChartTests(unittest.TestCase):
    def test_gadget_namespace_and_rbac(self):
        app = applications("platform-overlays/management-k3s")["inspektor-gadget"]
        source = app["spec"]["source"]
        helm = source["helm"]
        with tempfile.TemporaryDirectory() as temp:
            values = Path(temp) / "values.yaml"
            values.write_text(helm["values"])
            command = [
                "helm", "template", helm["releaseName"], source["chart"],
                "--repo", source["repoURL"], "--version", source["targetRevision"],
                "--namespace", app["spec"]["destination"]["namespace"],
                "--values", str(values),
            ]
            for parameter in helm.get("parameters", []):
                command += ["--set", f"{parameter['name']}={parameter['value']}"]
            result = subprocess.run(command, capture_output=True, text=True, timeout=300)
            self.assertEqual(result.returncode, 0, result.stderr)
            resources = [item for item in yaml.safe_load_all(result.stdout) if item]
            for item in resources:
                if item["kind"] in ("DaemonSet", "ConfigMap", "ServiceAccount", "Role", "RoleBinding"):
                    self.assertEqual(item["metadata"]["namespace"], "gadget")
                if item["kind"] in ("RoleBinding", "ClusterRoleBinding"):
                    for subject in item.get("subjects", []):
                        if subject["kind"] == "ServiceAccount":
                            namespace = subject.get("namespace", item["metadata"].get("namespace"))
                            self.assertEqual(namespace, "gadget")
            daemonset = next(item for item in resources if item["kind"] == "DaemonSet")
            self.assertEqual(daemonset["metadata"]["name"], "gadget")
            self.assertEqual(daemonset["spec"]["template"]["metadata"]["labels"]["k8s-app"], "gadget")
            config = next(item for item in resources
                          if item["kind"] == "ConfigMap" and item["metadata"]["name"] == "gadget")
            settings = yaml.safe_load(config["data"]["config.yaml"])
            self.assertEqual(settings["gadget-namespace"], "gadget")
            self.assertEqual(settings["containerd-socketpath"], "/run/k3s/containerd/containerd.sock")

    def test_nfd_gpu_discovery_chart(self):
        app = applications("platform-overlays/management-k3s")["node-feature-discovery"]
        source = app["spec"]["source"]
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp) / "nfd"
            subprocess.run(
                ["git", "clone", "--depth", "1", "--filter=blob:none", "--sparse",
                 "--branch", source["targetRevision"], source["repoURL"], str(repo)],
                check=True, capture_output=True, text=True, timeout=300,
            )
            subprocess.run(
                ["git", "-C", str(repo), "sparse-checkout", "set", source["path"]],
                check=True, capture_output=True, text=True, timeout=300,
            )
            values = Path(temp) / "values.yaml"
            values.write_text(source["helm"]["values"])
            result = subprocess.run(
                ["helm", "template", source["helm"]["releaseName"], str(repo / source["path"]),
                 "--namespace", app["spec"]["destination"]["namespace"],
                 "--include-crds", "--values", str(values)],
                capture_output=True, text=True, timeout=300,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            resources = [item for item in yaml.safe_load_all(result.stdout) if item]
            crds = {item["metadata"]["name"] for item in resources
                    if item["kind"] == "CustomResourceDefinition"}
            self.assertIn("nodefeatures.nfd.k8s-sigs.io", crds)
            self.assertIn("nodefeaturerules.nfd.k8s-sigs.io", crds)
            workloads = {item["metadata"]["name"]: item for item in resources
                         if item["kind"] in ("DaemonSet", "Deployment")}
            self.assertEqual(set(workloads), {
                "node-feature-discovery-master", "node-feature-discovery-worker",
                "node-feature-discovery-gc",
            })
            self.assertFalse(any(item["kind"] == "Job" for item in resources))
            for name, workload in workloads.items():
                pod = workload["spec"]["template"]["spec"]
                for container in pod["containers"]:
                    self.assertEqual(container["image"], "registry.k8s.io/nfd/node-feature-discovery:v0.20.1")
                    security = container["securityContext"]
                    self.assertFalse(security.get("privileged", False))
                    self.assertFalse(security["allowPrivilegeEscalation"])
                    self.assertTrue(security["readOnlyRootFilesystem"])
                    self.assertTrue(security["runAsNonRoot"])
                    self.assertEqual(security["capabilities"]["drop"], ["ALL"])
                    self.assertEqual(security["seccompProfile"], {"type": "RuntimeDefault"})
                    self.assertIn("memory", container["resources"]["limits"])
                if name.endswith("-worker"):
                    self.assertEqual(pod["nodeSelector"]["kubernetes.io/os"], "linux")
                    for mount in pod["containers"][0]["volumeMounts"]:
                        if mount["name"].startswith("host-"):
                            self.assertTrue(mount["readOnly"])
                if name.endswith("-master"):
                    self.assertIn("-extra-label-ns=intel.feature.node.kubernetes.io",
                                  pod["containers"][0]["args"])
            configs = [item for item in resources if item["kind"] == "ConfigMap"]
            worker = next(item for item in configs if item["metadata"]["name"].endswith("-worker-conf"))
            config = yaml.safe_load(worker["data"]["nfd-worker.conf"])
            self.assertEqual(config["core"]["featureSources"], ["pci", "kernel"])
            self.assertEqual(config["core"]["labelSources"], [])
            self.assertEqual(config["sources"]["pci"]["deviceClassWhitelist"], ["03"])

    def test_remaining_apparmor_fixes_are_k3s_only(self):
        for cluster in ("management-k3s", "management-kind"):
            for name in ("metallb", "policy-reporter"):
                with self.subTest(cluster=cluster, chart=name), tempfile.TemporaryDirectory() as temp:
                    source = applications(f"platform-overlays/{cluster}")[name]["spec"]["source"]
                    helm = source["helm"]
                    values = Path(temp) / "values.yaml"
                    values.write_text(helm.get("values", "{}"))
                    command = [
                        "helm", "template", helm["releaseName"], source["chart"],
                        "--repo", source["repoURL"], "--version", source["targetRevision"],
                        "--namespace", "metallb-system" if name == "metallb" else "kyverno",
                        "--values", str(values),
                    ]
                    for parameter in helm.get("parameters", []):
                        command += ["--set", f"{parameter['name']}={parameter['value']}"]
                    result = subprocess.run(command, capture_output=True, text=True, timeout=300)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    resources = [item for item in yaml.safe_load_all(result.stdout) if item]
                    if name == "metallb":
                        workloads = {item["metadata"]["name"] for item in resources
                                     if item["kind"] in ("DaemonSet", "Deployment")}
                        self.assertIn("metallb-controller", workloads)
                        self.assertIn("metallb-speaker", workloads)
                        self.assertEqual("metallb-frr-k8s" in workloads, cluster != "management-k3s")
                    else:
                        for item in resources:
                            if item["kind"] != "Deployment":
                                continue
                            for container in item["spec"]["template"]["spec"]["containers"]:
                                security = container.get("securityContext", {})
                                if cluster == "management-k3s" and container["name"] == "policy-reporter":
                                    self.assertEqual(security["appArmorProfile"], {"type": "Unconfined"})
                                    self.assertTrue(security["runAsNonRoot"])
                                    self.assertTrue(security["readOnlyRootFilesystem"])
                                    self.assertFalse(security["allowPrivilegeEscalation"])
                                    self.assertEqual(security["capabilities"]["drop"], ["ALL"])
                                    self.assertEqual(security["seccompProfile"], {"type": "RuntimeDefault"})
                                else:
                                    self.assertNotIn("appArmorProfile", security)

    def test_nginx_apparmor_exception_is_k3s_only(self):
        for cluster in ("management-k3s", "management-kind", "management"):
            with self.subTest(cluster=cluster), tempfile.TemporaryDirectory() as temp:
                source = applications(f"platform-overlays/{cluster}")["nginx-gateway"]["spec"]["source"]
                helm = source["helm"]
                values = Path(temp) / "values.yaml"
                values.write_text(helm.get("values", "{}"))
                command = [
                    "helm", "template", helm["releaseName"],
                    f"oci://{source['repoURL']}/{source['chart']}",
                    "--version", source["targetRevision"], "--namespace", "nginx-gateway",
                    "--values", str(values),
                ]
                for parameter in helm["parameters"]:
                    command += ["--set", f"{parameter['name']}={parameter['value']}"]
                result = subprocess.run(command, capture_output=True, text=True, timeout=300)
                self.assertEqual(result.returncode, 0, result.stderr)
                resources = [item for item in yaml.safe_load_all(result.stdout) if item]
                proxy = next(item for item in resources if item["kind"] == "NginxProxy")
                patches = proxy["spec"]["kubernetes"]["deployment"].get("patches", [])
                if cluster == "management-k3s":
                    self.assertEqual(len(patches), 1)
                    self.assertEqual(patches[0]["type"], "StrategicMerge")
                    patch_value = patches[0]["value"]
                    self.assertEqual(patch_value, {"spec": {"template": {"spec": {
                        "containers": [{"name": "nginx", "securityContext": {
                            "appArmorProfile": {"type": "Unconfined"},
                        }}],
                    }}}})
                    self.assertEqual(proxy["spec"]["kubernetes"]["service"]["type"], "LoadBalancer")
                else:
                    self.assertEqual(patches, [])
                controller = next(item for item in resources if item["kind"] == "Deployment")
                pod = controller["spec"]["template"]["spec"]
                self.assertNotIn("appArmorProfile", pod.get("securityContext", {}))
                for container in pod["containers"]:
                    self.assertNotIn("appArmorProfile", container.get("securityContext", {}))

    def test_postgresql_security_context(self):
        for cluster in ("management-k3s", "management-kind"):
            with self.subTest(cluster=cluster):
                source = applications(f"platform-overlays/{cluster}")["kyverno"]["spec"]["source"]
                command = [
                    "helm", "template", "kyverno", source["chart"],
                    "--repo", source["repoURL"], "--version", source["targetRevision"],
                    "--namespace", "kyverno",
                ]
                for parameter in source["helm"]["parameters"]:
                    command += ["--set", f"{parameter['name']}={parameter['value']}"]
                result = subprocess.run(command, capture_output=True, text=True, timeout=300)
                self.assertEqual(result.returncode, 0, result.stderr)
                stateful = next(item for item in yaml.safe_load_all(result.stdout)
                                if item and item["kind"] == "StatefulSet"
                                and item["metadata"]["name"] == "kyverno-postgresql")
                pod = stateful["spec"]["template"]["spec"]
                container = next(item for item in pod["containers"] if item["name"] == "postgresql")
                security = container["securityContext"]
                if cluster == "management-k3s":
                    self.assertEqual(security["appArmorProfile"], {"type": "Unconfined"})
                else:
                    self.assertNotIn("appArmorProfile", security)
                self.assertEqual(security["seccompProfile"], {"type": "RuntimeDefault"})
                self.assertTrue(security["runAsNonRoot"])
                self.assertFalse(security["privileged"])
                self.assertFalse(security["allowPrivilegeEscalation"])
                self.assertEqual(security["capabilities"]["drop"], ["ALL"])
                self.assertTrue(stateful["spec"]["volumeClaimTemplates"])
                self.assertNotIn("appArmorProfile", pod.get("securityContext", {}))

    def test_k3s_chart_outputs(self):
        cases = [("management-k3s", name) for name in (
            "kube-prometheus-stack", "loki", "alloy", "nginx-gateway",
            "inspektor-gadget", "kubescape", "metrics-server",
        )] + [("management-kind", "loki")]
        for cluster, name in cases:
            apps = applications(f"platform-overlays/{cluster}")
            with self.subTest(cluster=cluster, chart=name), tempfile.TemporaryDirectory() as temp:
                source = apps[name]["spec"]["source"]
                helm = source["helm"]
                values_path = Path(temp) / "values.yaml"
                values_path.write_text(helm.get("values", "{}"))
                chart = source["chart"]
                command = ["helm", "template", helm["releaseName"], chart,
                           "--version", source["targetRevision"],
                           "--namespace", apps[name]["spec"]["destination"]["namespace"],
                           "--values", str(values_path)]
                if source["repoURL"].startswith("ghcr.io/"):
                    command[3] = f"oci://{source['repoURL']}/{chart}"
                else:
                    command += ["--repo", source["repoURL"]]
                for parameter in helm.get("parameters", []):
                    value = parameter["value"].replace(",", r"\,")
                    command += ["--set-string" if parameter.get("forceString") else "--set",
                                f"{parameter['name']}={value}"]
                result = subprocess.run(command, capture_output=True, text=True, timeout=300)
                self.assertEqual(result.returncode, 0, result.stderr)
                resources = list(yaml.safe_load_all(result.stdout))
                if name == "loki":
                    service = next(item for item in resources if item and item["kind"] == "Service"
                                   and item["metadata"]["name"] == "loki")
                    self.assertEqual(service["spec"].get("type", "ClusterIP"), "ClusterIP")
                    self.assertIn(3100, [port["port"] for port in service["spec"]["ports"]])
                    stateful = next(item for item in resources if item and item["kind"] == "StatefulSet")
                    claim = stateful["spec"]["volumeClaimTemplates"][0]["spec"]
                    if cluster == "management-k3s":
                        self.assertEqual(claim["storageClassName"], "local-path")
                if name == "kube-prometheus-stack":
                    prom = next(item for item in resources if item and item["kind"] == "Prometheus")
                    self.assertEqual(prom["spec"]["storage"]["volumeClaimTemplate"]["spec"]
                                     ["resources"]["requests"]["storage"], "10Gi")
                    self.assertEqual(prom["spec"]["retentionSize"], "8GB")
                    grafana = next(item for item in resources if item and item["kind"] == "Deployment"
                                   and item["metadata"]["name"] == "kube-prometheus-stack-grafana")
                    env = next(container["env"] for container in
                               grafana["spec"]["template"]["spec"]["containers"]
                               if container["name"] == "grafana")
                    password = next(item for item in env if item["name"] == "GF_SECURITY_ADMIN_PASSWORD")
                    self.assertEqual(password["valueFrom"]["secretKeyRef"]["name"], "grafana-admin")
                if name == "alloy":
                    daemonset = next(item for item in resources if item and item["kind"] == "DaemonSet")
                    self.assertTrue(any(volume.get("hostPath", {}).get("path") == "/var/log"
                                        for volume in daemonset["spec"]["template"]["spec"]["volumes"]))
                if name == "kubescape":
                    agents = [item for item in resources if item and item["kind"] == "DaemonSet"
                              and "node-agent" in item["metadata"]["name"]]
                    self.assertTrue(agents)
                    env = agents[0]["spec"]["template"]["spec"]["containers"][0]["env"]
                    self.assertIn({"name": "RUNTIME_PATH",
                                   "value": "/host/var/lib/rancher/k3s/data/current/bin/runc"}, env)
                if name == "metrics-server":
                    deployment = next(item for item in resources if item and item["kind"] == "Deployment")
                    args = deployment["spec"]["template"]["spec"]["containers"][0]["args"]
                    self.assertNotIn("--kubelet-insecure-tls", args)
                    self.assertIn("--kubelet-preferred-address-types=InternalIP,Hostname,InternalDNS", args)


if __name__ == "__main__":
    unittest.main()
