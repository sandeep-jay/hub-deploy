import os
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from tempfile import NamedTemporaryFile

import nox
import yaml

ROOT = Path(__file__).parent.resolve()
CONFIG = ROOT / "config"
CHARTS = ROOT / "charts"
SUPPORT_CHART = CHARTS / "support"


def tf_cluster_dir(cluster_name):
    return ROOT / "tf" / "clusters" / cluster_name


def cluster_dir(cluster_name):
    return ROOT / "clusters" / cluster_name


@dataclass
class Config:
    name: str | None = None
    release_name: str | None = None
    chart: str | None = None
    cluster: str | None = None
    namespace: str | None = None

    @property
    def cluster_dir(self):
        return cluster_dir(self.cluster)

    @property
    def tf_cluster_dir(self):
        return tf_cluster_dir(self.cluster)

    @property
    def common_config_dir(self):
        if self.chart:
            return CONFIG / self.chart / "_common"
        else:
            return None

    @property
    def config_dir(self):
        if self.chart and self.name:
            return CONFIG / self.chart / self.name
        else:
            return None

    @property
    def chart_dir(self):
        if self.chart:
            return CHARTS / self.chart
        else:
            return None

    @classmethod
    def load(cls):
        """Load deployment config for a given config/$chart/$name/_deploy.yaml"""
        config = {
            "name": os.environ.get("NAME", None),
            "chart": os.environ.get("CHART", "hub"),
            "cluster": os.environ.get("CLUSTER_NAME"),
        }
        config["release_name"] = config["name"]
        if config["name"] and config["chart"]:
            _deploy_yaml = CONFIG / config["chart"] / config["name"] / "_deploy.yaml"
            if _deploy_yaml.exists():
                with _deploy_yaml.open() as f:
                    config.update(yaml.safe_load(f))
        config.setdefault("namespace", config["name"])
        config.setdefault("release_name", config["name"])
        return cls(**config)


cfg = Config.load()


def require_chart(f):
    """Decorator to require $chart/$name to be specified"""

    @wraps(f)
    def _wrapped(session, *args, **kwargs):
        if not cfg.chart:
            session.error("Specify $CHART to deploy")
        if not cfg.name:
            session.error("Specify $NAME to deploy")
        if not cfg.config_dir.exists():
            session.error(f"No such directory: {cfg.config_dir}")
        return f(session, *args, **kwargs)

    return _wrapped


def require_cluster(f):
    """Decorator to requite cluster name to be specified"""

    @wraps(f)
    def _wrapped(session, *args, **kwargs):
        if not cfg.cluster:
            session.error("Specify $CHART and $NAME or $CLUSTER_NAME")
        return f(session, *args, **kwargs)

    return _wrapped


def set_kubeconfig(session, cluster_name: str) -> None:
    cluster_path = cluster_dir(cluster_name)
    kubeconfig = cluster_path / "kubeconfig.dec.yaml"
    if not kubeconfig.exists():
        load_kubeconfig(session, cluster_name, kubeconfig)
    assert kubeconfig.exists()
    os.environ["KUBECONFIG"] = str(kubeconfig)


def get_values_args(*values_dirs):
    args = []
    for values_dir in values_dirs:
        for values_yaml in values_dir.rglob("*.yaml"):
            if ".enc." not in values_yaml.name and not values_yaml.name.startswith("_"):
                args.extend(["--values", str(values_yaml)])
    return args


def load_kubeconfig(session, cluster_name: str, kubeconfig: Path) -> None:
    cluster_path = cluster_dir(cluster_name)
    config_file = cluster_path / "config.yaml"
    with config_file.open() as f:
        config = yaml.safe_load(f)
    env = os.environ.copy()
    gcp_cluster_name = config["gcp"].get("cluster_name", cluster_name)
    gcp_project = config["gcp"]["project"]
    gcp_zone = config["gcp"]["zone"]
    env["KUBECONFIG"] = kubeconfig
    # gcloud container clusters get-credentials --project=bids-jupyterhub demo --zone=us-central1
    session.run(
        "gcloud",
        "container",
        "clusters",
        "get-credentials",
        "--project",
        gcp_project,
        "--zone",
        gcp_zone,
        gcp_cluster_name,
        env=env,
        external=True,
    )


@nox.session
def tofu_apply(session):
    """apply tofu changes

    equivalent to nox -s tofu -- apply ...
    """
    session.notify("tofu", ["apply", *session.posargs])


@nox.session
@require_cluster
def tofu(session):
    """run any tofu command on a cluster"""
    session.chdir(cfg.tf_cluster_dir)
    session.run("tofu", *session.posargs, external=True)


def decrypt_file(session, src: Path):
    dest = src.parent / src.name.replace(".enc.", ".dec.")
    assert dest != src
    session.run("sops", "decrypt", src, "--output", dest, external=True)


@nox.session(python=False)
@require_cluster
def decrypt(session):
    cluster_path = cluster_dir(cfg.cluster)
    parents = [cluster_path]
    if cfg.config_dir:
        parents.append(cfg.config_dir)
    for parent_dir in parents:
        for src in parent_dir.rglob("*.enc.*"):
            decrypt_file(session, src)


@nox.session(python=False)
@require_cluster
def kubectl(session):
    decrypt(session)
    set_kubeconfig(session, cfg.cluster)
    session.run("kubectl", *session.posargs, external=True)


@nox.session(python=False)
@require_chart
def helm_upgrade_crds(session):
    decrypt(session)
    set_kubeconfig(session, cfg.cluster)
    session.run("helm", "dependency", "update", cfg.chart_dir, external=True)
    # apply any CRD upgrades (e.g. cert-manager, envoy gateway)
    # helm cannot upgrade CRDs
    # from https://github.com/traefik/traefik-helm-chart?tab=readme-ov-file#upgrade-the-standalone-traefik-chart
    with NamedTemporaryFile() as f:
        session.run("helm", "show", "crds", cfg.chart_dir, external=True, stdout=f)
        f.flush()
        session.run(
            "kubectl",
            "apply",
            "--server-side",
            "--force-conflicts",
            "-f",
            f.name,
            external=True,
        )


@nox.session
@require_chart
def helm_deploy(session):
    decrypt(session)
    set_kubeconfig(session, cfg.cluster)
    session.run("helm", "dependency", "update", cfg.chart_dir, external=True)
    values_args = []
    if cfg.common_config_dir:
        values_args.extend(get_values_args(cfg.common_config_dir))
    values_args.extend(get_values_args(cfg.config_dir))
    session.run(
        "helm",
        "upgrade",
        "--install",
        "--namespace",
        cfg.namespace,
        cfg.release_name,
        cfg.chart_dir,
        *values_args,
        external=True,
    )
