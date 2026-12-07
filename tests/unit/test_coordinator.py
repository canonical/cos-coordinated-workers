import dataclasses
import json
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from typing import Any, Dict, List, Set, Type
from unittest.mock import MagicMock, PropertyMock, patch
from urllib.parse import urlparse

import ops
import pytest
from charmlibs.nginx_k8s import NginxConfig
from charms.catalogue_k8s.v1.catalogue import CatalogueItem
from cosl.interfaces.utils import DataValidationError
from ops import RelationChangedEvent, testing

from coordinated_workers.coordinator import (
    ClusterRolesConfig,
    Coordinator,
    S3NotFoundError,
    TLSConfig,
)
from coordinated_workers.interfaces.cluster import (
    ClusterProvider,
    ClusterRemovedEvent,
    ClusterRequirerAppData,
    ClusterRequirerUnitData,
)
from tests.unit.test_worker import MyCharm

MOCK_CERTS_DATA = "<TLS_STUFF>"
MOCK_TLS_CONFIG = TLSConfig(MOCK_CERTS_DATA, MOCK_CERTS_DATA, MOCK_CERTS_DATA)


class _ReverseSortedSet(set):
    """A set that iterates (and pops) in reverse-sorted order.

    Used to simulate the arbitrary iteration order of sets across hook executions.
    """

    def __init__(self, iterable=(), key=None):
        super().__init__(iterable)
        self._key = key

    def __iter__(self):
        return iter(sorted(super().__iter__(), key=self._key, reverse=True))

    def pop(self):
        if not self:
            raise KeyError("pop from an empty set")
        item = next(iter(self))
        self.remove(item)
        return item


@contextmanager
def _reverse_sorted_relation_units():
    """Make every ``ops.Relation.units`` iterate in reverse-sorted unit name order."""
    original_init = ops.model.Relation.__init__

    def _init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        self.units = _ReverseSortedSet(self.units, key=lambda unit: unit.name)

    with patch.object(ops.model.Relation, "__init__", _init):
        yield


@contextmanager
def _reverse_sorted_relations():
    """Make every ``ops.Model.relations[endpoint]`` list relations in reverse relation id order."""
    original_getitem = ops.model.RelationMapping.__getitem__

    def _getitem(self, relation_name):
        return sorted(original_getitem(self, relation_name), key=lambda rel: rel.id, reverse=True)

    with patch.object(ops.model.RelationMapping, "__getitem__", _getitem):
        yield


@pytest.fixture(autouse=True)
def mock_policy_resource_manager():
    """Mock _get_policy_resource_manager to prevent lightkube Client instantiation in all tests."""
    with patch("coordinated_workers.service_mesh._get_policy_resource_manager") as mock_get_prm:
        # Create a mock PolicyResourceManager with the necessary methods
        mock_prm = MagicMock()
        mock_get_prm.return_value = mock_prm
        yield mock_get_prm


@pytest.fixture
def coordinator_state(nginx_container, exporter_container):
    requires_relations = {
        endpoint: testing.Relation(endpoint=endpoint, interface=interface["interface"])
        for endpoint, interface in {
            "my-logging": {"interface": "loki_push_api"},
            "my-charm-tracing": {"interface": "tracing"},
            "my-workload-tracing": {"interface": "tracing"},
        }.items()
    }
    requires_relations["my-certificates"] = testing.Relation(
        "my-certificates",
        interface="certificates",
        remote_app_data={
            "certificates": json.dumps(
                [
                    {
                        "certificate": MOCK_CERTS_DATA,
                        "ca": MOCK_CERTS_DATA,
                        "chain": MOCK_CERTS_DATA,
                        "certificate_signing_request": MOCK_CERTS_DATA,
                    }
                ]
            ),
        },
    )
    requires_relations["my-s3"] = testing.Relation(
        "my-s3",
        interface="s3",
        remote_app_data={
            "endpoint": "s3",
            "bucket": "foo-bucket",
            "access-key": "my-access-key",
            "secret-key": "my-secret-key",
        },
    )
    requires_relations["cluster_worker0"] = testing.Relation(
        "my-cluster",
        remote_app_name="worker0",
        remote_app_data=ClusterRequirerAppData(role="read").dump(),
        remote_units_data={
            0: ClusterRequirerUnitData(
                juju_topology={
                    "model": "test-model",
                    "application": "reader",
                    "unit": "reader/0",
                    "charm_name": "test-reader",
                },
                address="something",
            ).dump()
        },
    )
    requires_relations["cluster_worker1"] = testing.Relation(
        "my-cluster",
        remote_app_name="worker1",
        remote_app_data=ClusterRequirerAppData(role="write").dump(),
        remote_units_data={
            0: ClusterRequirerUnitData(
                juju_topology={
                    "model": "test-model",
                    "application": "writer",
                    "unit": "writer/0",
                    "charm_name": "test-writer",
                },
                address="something",
            ).dump(),
            1: ClusterRequirerUnitData(
                juju_topology={
                    "model": "test-model",
                    "application": "writer",
                    "unit": "writer/1",
                    "charm_name": "test-writer",
                },
                address="something",
            ).dump(),
        },
    )
    requires_relations["cluster_worker2"] = testing.Relation(
        "my-cluster",
        remote_app_name="worker2",
        remote_app_data=ClusterRequirerAppData(role="backend").dump(),
        remote_units_data={
            0: ClusterRequirerUnitData(
                juju_topology={
                    "model": "test-model",
                    "application": "backender",
                    "unit": "backender/0",
                    "charm_name": "test-backender",
                },
                address="something",
            ).dump()
        },
    )

    provides_relations = {
        endpoint: testing.Relation(endpoint=endpoint, interface=interface["interface"])
        for endpoint, interface in {
            "my-dashboards": {"interface": "grafana_dashboard"},
            "my-metrics": {"interface": "prometheus_scrape"},
        }.items()
    }

    peer_relations = [testing.PeerRelation(endpoint="peers")]

    return testing.State(
        containers={
            nginx_container,
            exporter_container,
        },
        relations=list(requires_relations.values())
        + list(provides_relations.values())
        + peer_relations,
    )


@pytest.fixture()
def coordinator_charm(request):
    class MyCoordinator(ops.CharmBase):
        META = {
            "name": "foo-app",
            "requires": {
                "my-certificates": {"interface": "certificates"},
                "my-cluster": {"interface": "cluster"},
                "my-logging": {"interface": "loki_push_api"},
                "my-charm-tracing": {"interface": "tracing", "limit": 1},
                "my-workload-tracing": {"interface": "tracing", "limit": 1},
                "my-s3": {"interface": "s3"},
                "my-ds-exchange-require": {"interface": "grafana_datasource_exchange"},
                "my-service-mesh": {"interface": "service_mesh", "limit": 1},
                "my-service-mesh-require-cmr-mesh": {"interface": "cross_model_mesh"},
            },
            "provides": {
                "my-dashboards": {"interface": "grafana_dashboard"},
                "my-metrics": {"interface": "prometheus_scrape"},
                "my-ds-exchange-provide": {"interface": "grafana_datasource_exchange"},
                "my-service-mesh-provide-cmr-mesh": {"interface": "cross_model_mesh"},
            },
            "containers": {
                "nginx": {"type": "oci-image"},
                "nginx-prometheus-exporter": {"type": "oci-image"},
            },
            "peers": {
                "peers": {"interface": "coordinator_peers"},
            },
        }

        _worker_ports = None

        def __init__(self, framework: ops.Framework):
            super().__init__(framework)
            # Note: Here it is a good idea not to use context mgr because it is "ops aware"
            self.coordinator = Coordinator(
                charm=self,
                # Roles were take from loki-coordinator-k8s-operator
                roles_config=ClusterRolesConfig(
                    roles={"all", "read", "write", "backend"},
                    meta_roles={"all": {"all", "read", "write", "backend"}},
                    minimal_deployment={
                        "read",
                        "write",
                        "backend",
                    },
                ),
                external_url="https://foo.example.com",
                worker_metrics_port=123,
                endpoints={
                    "certificates": "my-certificates",
                    "cluster": "my-cluster",
                    "grafana-dashboards": "my-dashboards",
                    "logging": "my-logging",
                    "metrics": "my-metrics",
                    "charm-tracing": "my-charm-tracing",
                    "workload-tracing": "my-workload-tracing",
                    "s3": "my-s3",
                    "send-datasource": "my-ds-exchange-provide",
                    "receive-datasource": "my-ds-exchange-require",
                    "catalogue": None,
                    "service-mesh": "my-service-mesh",
                    "service-mesh-provide-cmr-mesh": "my-service-mesh-provide-cmr-mesh",
                    "service-mesh-require-cmr-mesh": "my-service-mesh-require-cmr-mesh",
                },
                nginx_config=NginxConfig("localhost", [], {}),
                workers_config=lambda coordinator: (
                    f"workers configuration for {coordinator._charm.meta.name}"
                ),
                worker_ports=self._worker_ports,
                # nginx_options: Optional[NginxMappingOverrides] = None,
                # is_coherent: Optional[Callable[[ClusterProvider, ClusterRolesConfig], bool]] = None,
                # is_recommended: Optional[Callable[[ClusterProvider, ClusterRolesConfig], bool]] = None,
            )

    return MyCoordinator


def test_worker_roles_subset_of_minimal_deployment(
    coordinator_state: testing.State, coordinator_charm: ops.CharmBase
):
    # Test that the combination of worker roles is a subset of the minimal deployment roles

    # GIVEN a coordinator_charm
    ctx = testing.Context(coordinator_charm, meta=coordinator_charm.META)

    # AND a coordinator_state defining relations to worker charms with incomplete distributed roles
    missing_backend_worker_relation = {
        relation
        for relation in coordinator_state.relations
        # exclude peer relations from the search
        if isinstance(relation, ops.testing.Relation) and relation.remote_app_name != "worker2"
    }

    # WHEN we process any event
    with ctx(
        ctx.on.update_status(),
        state=dataclasses.replace(coordinator_state, relations=missing_backend_worker_relation),
    ) as mgr:
        charm: coordinator_charm = mgr.charm

        # THEN the deployment is not coherent
        assert not charm.coordinator.is_coherent


def test_worker_ports_published(
    coordinator_state: testing.State,
    coordinator_charm: ops.CharmBase,
):
    ports_per_role = {"read": (10, 22), "write": (1, 2132)}

    def _worker_ports(_, role):
        return ports_per_role.get(role, ())

    coordinator_charm._worker_ports = _worker_ports

    # GIVEN a coordinator_charm that has these ports configured
    ctx = testing.Context(coordinator_charm, meta=coordinator_charm.META)

    # WHEN we process any event
    state_out = ctx.run(
        ctx.on.update_status(),
        state=dataclasses.replace(coordinator_state, leader=True),
    )
    # THEN the ports are correctly distributed to the workers via their relations
    worker_relations = state_out.get_relations("my-cluster")
    for relation in worker_relations:
        remote_worker_role = json.loads(relation.remote_app_data["role"])
        expected_ports = ports_per_role.get(remote_worker_role, ())

        assert set(json.loads(relation.local_app_data.get("worker_ports", ()))) == set(
            expected_ports
        )


def test_without_s3_integration_raises_error(
    coordinator_state: testing.State, coordinator_charm: ops.CharmBase
):
    # Test that a charm without an s3 integration raises S3NotFoundError

    # GIVEN a coordinator charm without an s3 integration
    ctx = testing.Context(coordinator_charm, meta=coordinator_charm.META)
    relations_without_s3 = {
        relation for relation in coordinator_state.relations if relation.endpoint != "my-s3"
    }

    # WHEN we process any event
    with ctx(
        ctx.on.update_status(),
        state=dataclasses.replace(coordinator_state, relations=relations_without_s3),
    ) as mgr:
        # THEN the _s3_config method raises an S3NotFoundError
        with pytest.raises(S3NotFoundError):
            mgr.charm.coordinator._s3_config


@pytest.mark.parametrize("region", (None, "canada"))
@pytest.mark.parametrize("tls_ca_chain", (None, ["my ca chain"]))
@pytest.mark.parametrize("bucket", ("bucky",))
@pytest.mark.parametrize("secret_key", ("foo",))
@pytest.mark.parametrize("access_key", ("foo",))
@pytest.mark.parametrize(
    "endpoint, endpoint_stripped",
    (
        ("example.com", "example.com"),
        ("http://example.com", "example.com"),
        ("https://example.com", "example.com"),
    ),
)
def test_s3_integration(
    coordinator_state: testing.State,
    coordinator_charm: ops.CharmBase,
    region,
    endpoint,
    endpoint_stripped,
    secret_key,
    access_key,
    bucket,
    tls_ca_chain,
):
    # Test that a charm with a s3 integration gives the expected _s3_config

    # GIVEN a coordinator charm with a s3 integration
    ctx = testing.Context(coordinator_charm, meta=coordinator_charm.META)
    s3_relation = coordinator_state.get_relations("my-s3")[0]
    relations_except_s3 = [
        relation for relation in coordinator_state.relations if relation.endpoint != "my-s3"
    ]
    s3_app_data = {
        k: json.dumps(v)
        for k, v in {
            **({"region": region} if region else {}),
            **({"tls-ca-chain": tls_ca_chain} if tls_ca_chain else {}),
            "endpoint": endpoint,
            "access-key": access_key,
            "secret-key": secret_key,
            "bucket": bucket,
        }.items()
    }

    # WHEN we process any event
    with ctx(
        ctx.on.update_status(),
        state=dataclasses.replace(
            coordinator_state,
            leader=True,
            relations=relations_except_s3
            + [dataclasses.replace(s3_relation, remote_app_data=s3_app_data)],
        ),
    ) as mgr:
        # THEN the s3_connection_info method returns the expected data structure
        coordinator: Coordinator = mgr.charm.coordinator
        assert coordinator.s3_connection_info.region == region
        assert coordinator.s3_connection_info.bucket == bucket
        assert coordinator.s3_connection_info.endpoint == endpoint
        assert coordinator.s3_connection_info.secret_key == secret_key
        assert coordinator.s3_connection_info.access_key == access_key
        assert coordinator.s3_connection_info.tls_ca_chain == tls_ca_chain
        assert coordinator._s3_config["endpoint"] == endpoint_stripped
        assert coordinator._s3_config["insecure"] is not (
            tls_ca_chain or urlparse(endpoint).scheme == "https"
        )


@pytest.mark.parametrize(
    "endpoint, tls_ca_chain, expected_endpoint",
    (
        ("http://192.0.2.1:80", None, "192.0.2.1"),
        ("http://192.0.2.1:80/", None, "192.0.2.1/"),
        ("https://192.0.2.1:443", None, "192.0.2.1"),
        ("https://192.0.2.1:443", ["my ca chain"], "192.0.2.1"),
        ("HTTPS://192.0.2.1:443", None, "192.0.2.1"),
        ("http://example.com:80", None, "example.com"),
        ("https://example.com:443", None, "example.com"),
        ("http://192.0.2.1:8333", None, "192.0.2.1:8333"),
        ("https://192.0.2.1:8443", None, "192.0.2.1:8443"),
        ("http://192.0.2.1:443", None, "192.0.2.1:443"),
        ("https://192.0.2.1:80", None, "192.0.2.1:80"),
        ("http://192.0.2.1:80", ["my ca chain"], "192.0.2.1:80"),
        ("192.0.2.1:80", None, "192.0.2.1"),
        ("192.0.2.1:443", ["my ca chain"], "192.0.2.1"),
        ("192.0.2.1:443", None, "192.0.2.1:443"),
        ("http://[::1]:80", None, "[::1]"),
        ("https://[2001:db8::1]:443", None, "[2001:db8::1]"),
        ("http://[::1]:8080", None, "[::1]:8080"),
        ("http://example.com:invalid", None, "example.com:invalid"),
    ),
)
def test_s3_endpoint_default_port_stripping(
    coordinator_state: testing.State,
    coordinator_charm: ops.CharmBase,
    endpoint: str,
    tls_ca_chain: Any,
    expected_endpoint: str,
):
    ctx = testing.Context(coordinator_charm, meta=coordinator_charm.META)
    s3_relation = coordinator_state.get_relations("my-s3")[0]
    relations_except_s3 = [
        relation for relation in coordinator_state.relations if relation.endpoint != "my-s3"
    ]
    s3_app_data = {
        k: json.dumps(v)
        for k, v in {
            **({"tls-ca-chain": tls_ca_chain} if tls_ca_chain else {}),
            "endpoint": endpoint,
            "access-key": "foo",
            "secret-key": "bar",
            "bucket": "bucky",
        }.items()
    }

    with ctx(
        ctx.on.update_status(),
        state=dataclasses.replace(
            coordinator_state,
            leader=True,
            relations=relations_except_s3
            + [dataclasses.replace(s3_relation, remote_app_data=s3_app_data)],
        ),
    ) as mgr:
        coordinator: Coordinator = mgr.charm.coordinator
        assert coordinator._s3_config["endpoint"] == expected_endpoint


def test_tracing_receivers_urls(
    coordinator_state: testing.State, coordinator_charm: ops.CharmBase
):
    charm_tracing_relation = testing.Relation(
        endpoint="my-charm-tracing",
        remote_app_data={
            "receivers": json.dumps(
                [{"protocol": {"name": "otlp_http", "type": "http"}, "url": "1.2.3.4:4318"}]
            )
        },
    )
    workload_tracing_relation = testing.Relation(
        endpoint="my-workload-tracing",
        remote_app_data={
            "receivers": json.dumps(
                [
                    {"protocol": {"name": "otlp_http", "type": "http"}, "url": "5.6.7.8:4318"},
                    {"protocol": {"name": "otlp_grpc", "type": "grpc"}, "url": "5.6.7.8:4317"},
                ]
            )
        },
    )
    ctx = testing.Context(coordinator_charm, meta=coordinator_charm.META)

    with ctx(
        ctx.on.update_status(),
        state=dataclasses.replace(
            coordinator_state, relations=[charm_tracing_relation, workload_tracing_relation]
        ),
    ) as mgr:
        coordinator: Coordinator = mgr.charm.coordinator
        assert coordinator._charm_tracing_receivers_urls == {
            "otlp_http": "1.2.3.4:4318",
        }
        assert coordinator._workload_tracing_receivers_urls == {
            "otlp_http": "5.6.7.8:4318",
            "otlp_grpc": "5.6.7.8:4317",
        }


def find_relation(relations, endpoint):
    return next(filter(lambda r: r.endpoint == endpoint, relations))


@pytest.mark.parametrize("tls", (True, False))
def test_charm_tracing_configured(
    coordinator_state: testing.State, coordinator_charm: ops.CharmBase, tls: bool, tmp_path
):
    # GIVEN a charm tracing integration (and tls?)
    relations = set(coordinator_state.relations)

    url = "1.2.3.4:4318"
    charm_tracing_relation = testing.Relation(
        endpoint="my-charm-tracing",
        remote_app_data={
            "receivers": json.dumps(
                [{"protocol": {"name": "otlp_http", "type": "http"}, "url": url}]
            )
        },
    )
    relations.remove(find_relation(relations, "my-charm-tracing"))
    relations.add(charm_tracing_relation)

    certs_relation = find_relation(relations, "my-certificates")
    if tls:

        def tls_mock():
            stack = ExitStack()
            stack.enter_context(
                patch.object(
                    Coordinator,
                    "tls_config",
                    new_callable=PropertyMock,
                    return_value=MOCK_TLS_CONFIG,
                )
            )
            stack.enter_context(
                patch(
                    "charmlibs.nginx_k8s._tls_config.TLSConfigManager.CA_CERT_PATH",
                    new=tmp_path / "rootcacert",
                )
            )
            stack.enter_context(
                patch("charmlibs.nginx_k8s._nginx.Nginx.CA_CERT_PATH", new=tmp_path / "rootcacert")
            )
            return stack
    else:

        def tls_mock():
            return nullcontext()

        relations.remove(certs_relation)

    # WHEN we receive any event
    with tls_mock():
        ctx = testing.Context(coordinator_charm, meta=coordinator_charm.META)
        # THEN the coordinator has called ops_tracing.set_destination with the expected params
        with patch("ops_tracing.set_destination") as p:
            ctx.run(
                ctx.on.update_status(),
                state=dataclasses.replace(coordinator_state, relations=relations),
            )
    p.assert_called_with(url=url + "/v1/traces", ca=MOCK_CERTS_DATA if tls else None)


@pytest.mark.parametrize(
    "event",
    (
        testing.CharmEvents.update_status(),
        testing.CharmEvents.start(),
        testing.CharmEvents.install(),
        testing.CharmEvents.config_changed(),
    ),
)
def test_invalid_databag_content(
    coordinator_charm: ops.CharmBase, event, nginx_container, exporter_container
):
    # Test Invalid relations databag for ClusterProvider.gather_addresses_by_role

    # GIVEN a coordinator charm with a cluster relation and invalid remote databag contents
    requires_relations = {
        endpoint: testing.Relation(endpoint=endpoint, interface=interface["interface"])
        for endpoint, interface in {
            "my-certificates": {"interface": "certificates"},
            "my-logging": {"interface": "loki_push_api"},
            "my-charm-tracing": {"interface": "tracing"},
            "my-workload-tracing": {"interface": "tracing"},
        }.items()
    }
    requires_relations["cluster_worker0"] = testing.Relation(
        "my-cluster",
        remote_app_name="worker0",
        remote_app_data=ClusterRequirerAppData(role="read").dump(),
    )
    requires_relations["cluster_worker1"] = testing.Relation(
        "my-cluster",
        remote_app_name="worker1",
        remote_app_data=ClusterRequirerAppData(role="read").dump(),
    )
    requires_relations["cluster_worker2"] = testing.Relation(
        "my-cluster",
        remote_app_name="worker2",
    )

    provides_relations = {
        endpoint: testing.Relation(endpoint=endpoint, interface=interface["interface"])
        for endpoint, interface in {
            "my-dashboards": {"interface": "grafana_dashboard"},
            "my-metrics": {"interface": "prometheus_scrape"},
        }.items()
    }

    invalid_databag_state = testing.State(
        containers={
            nginx_container,
            exporter_container,
        },
        relations=list(requires_relations.values()) + list(provides_relations.values()),
    )

    # WHEN: the coordinator processes any event
    ctx = testing.Context(coordinator_charm, meta=coordinator_charm.META)
    with ctx(event, invalid_databag_state) as manager:
        cluster = manager.charm.coordinator.cluster
        # THEN the coordinator sets unit to blocked since the cluster is inconsistent with the missing relation.
        cluster.gather_addresses_by_role()
        manager.run()
    assert cluster.model.unit.status == ops.BlockedStatus("[consistency] Cluster inconsistent.")


@pytest.mark.parametrize("app", (True, False))
def test_invalid_app_or_unit_databag(
    coordinator_charm: ops.CharmBase, coordinator_state, app: bool
):
    # Test that when a relation changes and either the app or unit data is invalid
    #   the worker emits a ClusterRemovedEvent

    # WHEN you define a properly configured charm
    ctx = testing.Context(
        MyCharm,
        meta={
            "name": "foo",
            "requires": {"cluster": {"interface": "cluster"}},
            "containers": {"foo": {"type": "oci-image"}},
        },
        config={"options": {"role-all": {"type": "boolean", "default": True}}},
    )

    # IF the relation data is invalid (forced by the patched Exception)
    object_to_patch = (
        "coordinated_workers.interfaces.cluster.ClusterProviderAppData.load"
        if app
        else "coordinated_workers.interfaces.cluster.ClusterRequirerUnitData.load"
    )

    with patch(object_to_patch, side_effect=DataValidationError("Mock error")):
        # AND the relation changes
        relation = testing.Relation("cluster")

        ctx.run(
            ctx.on.relation_changed(relation),
            testing.State(
                containers={testing.Container("foo", can_connect=True)}, relations={relation}
            ),
        )

    # NOTE: this difference should not exist, and the ClusterRemovedEvent should always
    #   be emitted in case of corrupted data

    # THEN the charm emits a ClusterRemovedEvent
    if app:
        assert len(ctx.emitted_events) == 2
        assert isinstance(ctx.emitted_events[0], RelationChangedEvent)
        assert isinstance(ctx.emitted_events[1], ClusterRemovedEvent)
    else:
        assert len(ctx.emitted_events) == 1
        assert isinstance(ctx.emitted_events[0], RelationChangedEvent)


def _check_coordinator_scrape_jobs(
    state: ops.testing.State,
    expected_job_count: int,
    n_worker_units: int = 4,  # they are 4 in the default coordinator_state
) -> List[Dict[str, Any]]:
    """Validate the structure and content of generated scrape jobs.

    Args:
        state: scenario.State
        expected_job_count: Expected number of scrape jobs for the coordinator only
        n_worker_units: Number of worker units
    """
    rel = state.get_relations("my-metrics")[0]
    jobs = json.loads(rel.local_app_data["scrape_jobs"])

    # Verify number of jobs
    # n jobs will always be there: those are the worker jobs for the roles we
    # defined in the default coordinator_state
    assert len(jobs) == expected_job_count + n_worker_units

    # assumption: jobs without relabel_configs are coordinator jobs; all others are worker jobs
    coordinator_jobs = [j for j in jobs if not j.get("relabel_configs")]
    assert len(coordinator_jobs) == expected_job_count

    # Verify job structure
    for job in coordinator_jobs:
        assert "static_configs" in job
        assert len(job["static_configs"]) == 1
        assert "targets" in job["static_configs"][0]
        assert "labels" in job["static_configs"][0]
        assert "juju_unit" in job["static_configs"][0]["labels"]

    return coordinator_jobs


@pytest.mark.parametrize(
    "event",
    (
        testing.CharmEvents.update_status(),
        testing.CharmEvents.start(),
        testing.CharmEvents.install(),
        testing.CharmEvents.config_changed(),
    ),
)
def test_coordinator_scrape_jobs_generation_single_unit(
    event,
    coordinator_charm: Type[ops.CharmBase],
    coordinator_state: ops.testing.State,
):
    """Test that in a single coordinator unit deployment, a single metric scrape job is published."""
    ctx = testing.Context(coordinator_charm, meta=coordinator_charm.META, app_name="coordinator")
    # GIVEN: A coordinator with a single unit (no remote peers) (this is the default coordinator_state)
    # WHEN: we receive any event
    state_out = ctx.run(event, dataclasses.replace(coordinator_state, leader=True))

    # THEN we have one job for the local unit, the rest are workers
    jobs = _check_coordinator_scrape_jobs(state_out, 1)

    # THEN: Exactly one scrape job should be generated for the local unit
    assert jobs[0]["static_configs"][0]["labels"]["juju_unit"] == "coordinator/0"
    # And: The target should use the correct port format (hostname:9113)
    assert jobs[0]["static_configs"][0]["targets"][0].endswith(":9113")


@pytest.mark.parametrize(
    "event",
    (
        testing.CharmEvents.update_status(),
        testing.CharmEvents.start(),
        testing.CharmEvents.install(),
        testing.CharmEvents.config_changed(),
    ),
)
def test_coordinator_scrape_jobs_generation_scaled(
    event,
    coordinator_charm: Type[ops.CharmBase],
    coordinator_state: ops.testing.State,
):
    ctx = testing.Context(coordinator_charm, meta=coordinator_charm.META, app_name="coordinator")
    # GIVEN: A coordinator with 3 units (local + 2 remote peers)
    # replace the default peer relation (in coordinator_state) with one which has some peer data
    relations: Set[ops.testing.RelationBase] = set(coordinator_state.relations)
    peer_relation: ops.testing.PeerRelation = coordinator_state.get_relations("peers")[0]
    relations.remove(peer_relation)

    # GIVEN: Two remote peers are available with their hostnames
    scaled_peer_relation = dataclasses.replace(
        peer_relation,
        peers_data={
            1: {"hostname": "peer1.com"},
            2: {"hostname": "peer2.com"},
        },
    )
    relations.add(scaled_peer_relation)

    scaled_state = dataclasses.replace(coordinator_state, leader=True, relations=relations)

    # WHEN any event occurs
    state_out = ctx.run(ctx.on.update_status(), scaled_state)
    jobs = _check_coordinator_scrape_jobs(state_out, 3)

    # THEN: Three scrape jobs should be generated (one for each unit)
    unit_labels = [job["static_configs"][0]["labels"]["juju_unit"] for job in jobs]
    assert "coordinator/0" in unit_labels  # Local unit
    assert "coordinator/1" in unit_labels  # Remote unit 1
    assert "coordinator/2" in unit_labels  # Remote unit 2

    # And: All targets should use the correct port format (hostname:9113)
    targets = [job["static_configs"][0]["targets"][0] for job in jobs]
    for target in targets:
        assert target.endswith(":9113")


def test_worker_scrape_jobs_sorted_by_unit(
    coordinator_charm: Type[ops.CharmBase],
    coordinator_state: ops.testing.State,
):
    # Test that the worker scrape jobs are published in a stable order, regardless of the
    # iteration order of cluster relations and relation.units (a set), so that the databag
    # doesn't flap between hooks.
    ctx = testing.Context(coordinator_charm, meta=coordinator_charm.META, app_name="coordinator")

    # GIVEN cluster relations with explicit IDs (neither alphabetical nor fixture order)
    non_cluster_relations = [r for r in coordinator_state.relations if r.endpoint != "my-cluster"]
    cluster_by_app = {r.remote_app_name: r for r in coordinator_state.get_relations("my-cluster")}
    base_id = max((r.id for r in non_cluster_relations), default=0) + 1
    relations = [
        *non_cluster_relations,
        dataclasses.replace(cluster_by_app["worker1"], id=base_id),
        dataclasses.replace(cluster_by_app["worker2"], id=base_id + 1),
        dataclasses.replace(cluster_by_app["worker0"], id=base_id + 2),
    ]
    state = dataclasses.replace(coordinator_state, leader=True, relations=relations)

    # AND cluster relations and relation units that are iterated in reverse-sorted order
    with _reverse_sorted_relations(), _reverse_sorted_relation_units():
        # WHEN any event occurs on the leader
        state_out = ctx.run(ctx.on.update_status(), state)

    # THEN the worker scrape jobs are ordered by cluster relation id, then by unit name
    jobs = json.loads(state_out.get_relations("my-metrics")[0].local_app_data["scrape_jobs"])
    worker_units = [
        next(r["replacement"] for r in job["relabel_configs"] if r["target_label"] == "juju_unit")
        for job in jobs
        if job.get("relabel_configs")
    ]
    assert worker_units == ["writer/0", "writer/1", "backender/0", "reader/0"]


def test_nginx_scrape_jobs_sorted_by_unit(
    coordinator_charm: Type[ops.CharmBase],
    coordinator_state: ops.testing.State,
):
    # Test that the coordinator (nginx) scrape jobs are sorted by unit name, regardless of the
    # iteration order of the peer units and of which unit is publishing them.

    # GIVEN coordinator/1 as the leader, with coordinator/0 and coordinator/2 as peers
    ctx = testing.Context(
        coordinator_charm, meta=coordinator_charm.META, app_name="coordinator", unit_id=1
    )
    peer_relation = coordinator_state.get_relations("peers")[0]
    relations = [r for r in coordinator_state.relations if r is not peer_relation]
    relations.append(
        dataclasses.replace(
            peer_relation,
            peers_data={0: {"hostname": "peer0.com"}, 2: {"hostname": "peer2.com"}},
        )
    )
    state = dataclasses.replace(coordinator_state, leader=True, relations=relations)

    # AND peer units that are iterated in reverse-sorted order
    with _reverse_sorted_relation_units():
        # WHEN any event occurs
        state_out = ctx.run(ctx.on.update_status(), state)

    # THEN the coordinator scrape jobs are sorted by unit name
    jobs = _check_coordinator_scrape_jobs(state_out, 3)
    assert [job["static_configs"][0]["labels"]["juju_unit"] for job in jobs] == [
        "coordinator/0",
        "coordinator/1",
        "coordinator/2",
    ]


def test_gather_addresses_by_role_sorted_keys(
    coordinator_charm: Type[ops.CharmBase],
    coordinator_state: ops.testing.State,
):
    # Test that gather_addresses_by_role produces deterministic role key ordering regardless of
    # relation order, unit order, and expanded meta-role set order.
    ctx = testing.Context(coordinator_charm, meta=coordinator_charm.META)
    non_cluster_relations = [r for r in coordinator_state.relations if r.endpoint != "my-cluster"]
    base_id = max((r.id for r in non_cluster_relations), default=0) + 1
    # GIVEN the 'all' meta-role relation has a lower relation id than the 'write' relation
    all_relation = testing.Relation(
        "my-cluster",
        id=base_id,
        remote_app_name="monolith",
        remote_app_data=ClusterRequirerAppData(role="all").dump(),
        remote_units_data={
            0: ClusterRequirerUnitData(
                juju_topology={
                    "model": "test-model",
                    "application": "monolith",
                    "unit": "monolith/0",
                    "charm_name": "test-monolith",
                },
                address="monolith-0.addr",
            ).dump()
        },
    )
    write_relation = testing.Relation(
        "my-cluster",
        id=base_id + 1,
        remote_app_name="writer",
        remote_app_data=ClusterRequirerAppData(role="write").dump(),
        remote_units_data={
            0: ClusterRequirerUnitData(
                juju_topology={
                    "model": "test-model",
                    "application": "writer",
                    "unit": "writer/0",
                    "charm_name": "test-writer",
                },
                address="writer-0.addr",
            ).dump()
        },
    )
    state = dataclasses.replace(
        coordinator_state, relations=[*non_cluster_relations, all_relation, write_relation]
    )

    orig_expand_roles = ClusterProvider._expand_roles

    def _reverse_expand_roles(self, role_string: str):
        return _ReverseSortedSet(orig_expand_roles(self, role_string))

    with (
        _reverse_sorted_relations(),
        _reverse_sorted_relation_units(),
        patch.object(ClusterProvider, "_expand_roles", _reverse_expand_roles),
    ):
        with ctx(ctx.on.update_status(), state=state) as mgr:
            addresses_by_role = mgr.charm.coordinator.cluster.gather_addresses_by_role()

    # THEN the roles (dict keys) are in a deterministic order: by relation id, then by expanded
    # role name, and each role maps to the addresses of all units serving it
    assert list(addresses_by_role.keys()) == ["all", "backend", "read", "write"]
    assert addresses_by_role["write"] == {"writer-0.addr", "monolith-0.addr"}
    assert addresses_by_role["read"] == {"monolith-0.addr"}


def test_get_address_from_role_is_deterministic(
    coordinator_charm: Type[ops.CharmBase],
    coordinator_state: ops.testing.State,
):
    # Test that get_address_from_role doesn't return an arbitrary element of the address set.
    ctx = testing.Context(coordinator_charm, meta=coordinator_charm.META)

    # GIVEN a write worker with several distinct unit addresses
    relations = [
        dataclasses.replace(
            r,
            remote_units_data={
                unit_id: ClusterRequirerUnitData(
                    juju_topology={
                        "model": "test-model",
                        "application": "writer",
                        "unit": f"writer/{unit_id}",
                        "charm_name": "test-writer",
                    },
                    address=f"writer-{unit_id}.addr",
                ).dump()
                for unit_id in (0, 1, 2)
            },
        )
        if r.endpoint == "my-cluster" and r.remote_app_name == "worker1"
        else r
        for r in coordinator_state.relations
    ]
    state = dataclasses.replace(coordinator_state, relations=relations)

    # AND the address sets returned by gather_addresses_by_role iterate/pop in reverse order
    orig_gather = ClusterProvider.gather_addresses_by_role

    def _reverse_address_sets(self):
        return {role: _ReverseSortedSet(addrs) for role, addrs in orig_gather(self).items()}

    with (
        _reverse_sorted_relations(),
        _reverse_sorted_relation_units(),
        patch.object(ClusterProvider, "gather_addresses_by_role", _reverse_address_sets),
    ):
        with ctx(ctx.on.update_status(), state=state) as mgr:
            # WHEN we ask for the address of that role
            address = mgr.charm.coordinator.cluster.get_address_from_role("write")

    # THEN we always get the same (smallest) address
    assert address == "writer-0.addr"


@pytest.mark.parametrize(
    ("hostname", "expected_app_hostname"),
    (
        (
            "foo-app-0.foo-app-headless.test.svc.cluster.local",
            "foo-app.test.svc.cluster.local",
        ),
        (
            "foo-app-0.foo-app-headless.test.svc.custom.domain",
            "foo-app.test.svc.custom.domain",
        ),
        (
            "foo-app-0.foo-app-headless.test.svc.custom.svc.domain",
            "foo-app.test.svc.custom.svc.domain",
        ),
        ("localhost", "localhost"),
        ("my.custom.domain", "my.custom.domain"),
        ("192.0.2.1", "192.0.2.1"),
    ),
)
def test_app_hostname(
    coordinator_charm: ops.CharmBase,
    hostname: str,
    expected_app_hostname: str,
):
    # GIVEN a hostname
    ctx = testing.Context(coordinator_charm, meta=coordinator_charm.META)

    # WHEN any event fires
    with ctx(ctx.on.update_status(), testing.State(model=testing.Model("test"))) as mgr:
        # THEN if hostname is a valid k8s pod fqdn, app_hostname is set to the k8s service fqdn
        # else app_hostname is set to whatever value hostname has
        assert (
            mgr.charm.coordinator.app_hostname(hostname, mgr.charm.app.name, mgr.charm.model.name)
            == expected_app_hostname
        )


def test_catalogue_integration(coordinator_state: testing.State):
    class MyCatalogCoord(ops.CharmBase):
        META = {
            "name": "foo-app",
            "requires": {
                "my-certificates": {"interface": "certificates"},
                "my-cluster": {"interface": "cluster"},
                "my-logging": {"interface": "loki_push_api"},
                "my-charm-tracing": {"interface": "tracing", "limit": 1},
                "my-workload-tracing": {"interface": "tracing", "limit": 1},
                "my-s3": {"interface": "s3"},
                "my-ds-exchange-require": {"interface": "grafana_datasource_exchange"},
                "my-catalogue": {"interface": "catalogue"},
            },
            "peers": {
                "my-peers": {
                    "interface": "coordinated_workers_peers",
                },
            },
            "provides": {
                "my-dashboards": {"interface": "grafana_dashboard"},
                "my-metrics": {"interface": "prometheus_scrape"},
                "my-ds-exchange-provide": {"interface": "grafana_datasource_exchange"},
            },
            "containers": {
                "nginx": {"type": "oci-image"},
                "nginx-prometheus-exporter": {"type": "oci-image"},
            },
        }

        _worker_ports = None

        def __init__(self, framework: ops.Framework):
            super().__init__(framework)
            # Note: Here it is a good idea not to use context mgr because it is "ops aware"
            self.coordinator = Coordinator(
                charm=self,
                # Roles were take from loki-coordinator-k8s-operator
                roles_config=ClusterRolesConfig(
                    roles={"all", "read", "write", "backend"},
                    meta_roles={"all": {"all", "read", "write", "backend"}},
                    minimal_deployment={
                        "read",
                        "write",
                        "backend",
                    },
                ),
                external_url="https://foo.example.com",
                worker_metrics_port=123,
                endpoints={
                    "certificates": "my-certificates",
                    "cluster": "my-cluster",
                    "grafana-dashboards": "my-dashboards",
                    "logging": "my-logging",
                    "metrics": "my-metrics",
                    "charm-tracing": "my-charm-tracing",
                    "workload-tracing": "my-workload-tracing",
                    "s3": "my-s3",
                    "send-datasource": "my-ds-exchange-provide",
                    "receive-datasource": "my-ds-exchange-require",
                    "catalogue": "my-catalogue",
                },
                nginx_config=NginxConfig("localhost", [], {}),
                workers_config=lambda coordinator: (
                    f"workers configuration for {coordinator._charm.meta.name}"
                ),
                worker_ports=self._worker_ports,
                catalogue_item=CatalogueItem("foo", "bar", "baz", "qux"),
                peer_relation="my-peers",
                # nginx_options: Optional[NginxMappingOverrides] = None,
                # is_coherent: Optional[Callable[[ClusterProvider, ClusterRolesConfig], bool]] = None,
            )

    # GIVEN a catalogue integration
    ctx = testing.Context(MyCatalogCoord, meta=MyCatalogCoord.META)
    catalogue_relation = testing.Relation(endpoint="my-catalogue")
    # Replace the default "peers" peer relation with "my-peers" to match this charm's META
    relations_without_default_peer = {
        r
        for r in coordinator_state.relations
        if not (isinstance(r, testing.PeerRelation) and r.endpoint == "peers")
    }
    relations_with_catalog = relations_without_default_peer.union(
        {catalogue_relation, testing.PeerRelation(endpoint="my-peers")}
    )

    # WHEN any event fires
    state_out = ctx.run(
        ctx.on.update_status(),
        dataclasses.replace(coordinator_state, leader=True, relations=relations_with_catalog),
    )

    # THEN the coordinator has published his catalogue item
    catalogue_relation_out = state_out.get_relation(catalogue_relation.id)
    assert catalogue_relation_out.local_app_data


@contextmanager
def patch_source_alert_rules():
    resources_base_path = Path(__file__).parent / "resources"
    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "coordinated_workers.coordinator.NGINX_ORIGINAL_METRICS_ALERT_RULES_PATH",
                new=resources_base_path / "metrics_alert_rules" / "nginx",
            )
        )

        stack.enter_context(
            patch(
                "coordinated_workers.coordinator.WORKER_ORIGINAL_METRICS_ALERT_RULES_PATH",
                new=resources_base_path / "metrics_alert_rules" / "workers",
            )
        )

        stack.enter_context(
            patch(
                "coordinated_workers.coordinator.ORIGINAL_LOGS_ALERT_RULES_PATH",
                new=resources_base_path / "logs_alert_rules",
            )
        )

        yield


@pytest.mark.parametrize("alerts_type", ("metrics", "logs"))
@pytest.mark.parametrize("workers_no", (1, 2))
def test_rendered_alert_rules(
    coordinator_charm: ops.CharmBase, coordinator_state, workers_no, alerts_type
):
    relation_endpoint = "my-metrics" if alerts_type == "metrics" else "my-logging"
    # ASSUMPTIONS from the sample files in ../resources
    # 4 includes the 2 centralised alert rules added by cos-lib
    coordinator_rules_no = 4 if alerts_type == "metrics" else 2
    worker_rules_no = 1 if alerts_type == "metrics" else 2

    # GIVEN a coordinator charm
    ctx = testing.Context(coordinator_charm, meta=coordinator_charm.META)
    # AND an S3 relation
    s3_relation = testing.Relation(
        "my-s3",
        interface="s3",
        remote_app_data={
            "endpoint": "s3",
            "bucket": "foo-bucket",
            "access-key": "my-access-key",
            "secret-key": "my-secret-key",
        },
    )
    # AND a COHERENT cluster of workers
    workers_relation = []
    for worker_no in range(workers_no):
        workers_relation.append(
            testing.Relation(
                "my-cluster",
                remote_app_name=f"worker{worker_no}",
                remote_app_data=ClusterRequirerAppData(role="all").dump(),
                remote_units_data={
                    0: ClusterRequirerUnitData(
                        juju_topology={
                            "model": "test-model",
                            "application": f"all-{worker_no}",
                            "unit": f"all-{worker_no}/0",
                            "charm_name": "test-all",
                        },
                        address="something",
                    ).dump()
                },
            )
        )
    # AND a <relation_endpoint> relation
    # can be either my-metrics or my-logging
    telemetry_relation = testing.Relation(relation_endpoint)

    # AND this is a leader unit
    state = dataclasses.replace(
        coordinator_state,
        relations={s3_relation, telemetry_relation, *workers_relation},
        leader=True,
    )

    # AND it has sample alert rules
    with patch_source_alert_rules():
        # WHEN a <relation_endpoint>_changed event fires
        state_out = ctx.run(ctx.on.relation_changed(telemetry_relation), state)

    target_relation = state_out.get_relations(relation_endpoint)[0]
    alert_rules_str = target_relation.local_app_data["alert_rules"]

    # THEN each worker has a rendered alert with its topology
    for worker_no in range(workers_no):
        worker_databag_topology = f'"juju_application": "all-{worker_no}"'
        # AND the worker topology appears as many times as there are alert rules for that worker
        assert alert_rules_str.count(worker_databag_topology) == worker_rules_no

    # AND the coordinator has a rendered alert with its topology
    coordinator_databag_topology = '"juju_application": "foo-app"'
    # AND the coordinator topology appears as many times as there are alert rules for that coordinator
    assert alert_rules_str.count(coordinator_databag_topology) == coordinator_rules_no

    # AND total alert rules = total rendered worker alerts + total rendered coordinated alerts
    alert_rules = json.loads(alert_rules_str)
    total_worker_rules_no = worker_rules_no * workers_no
    assert (
        sum(len(group["rules"]) for group in alert_rules["groups"])
        == total_worker_rules_no + coordinator_rules_no
    )


def test_coordinator_passes_service_mesh_labels_to_workers(
    mock_policy_resource_manager,
    coordinator_state: testing.State,
    coordinator_charm: ops.CharmBase,
):
    """Test that the Coordinator passes service mesh labels to the Workers via the Cluster relation."""
    # GIVEN a coordinator_charm
    ctx = testing.Context(coordinator_charm, meta=coordinator_charm.META)

    # AND a coordinator_state that is valid and includes a populated service mesh relation
    expected_labels = {"label1": "value1", "label2": "value2"}
    service_mesh_relation = testing.Relation(
        endpoint="my-service-mesh",
        interface="service_mesh",
        remote_app_data={
            "labels": json.dumps(expected_labels),
            "mesh_type": json.dumps("istio"),
        },
    )
    relations_with_service_mesh = [*coordinator_state.relations, service_mesh_relation]
    state_with_service_mesh = dataclasses.replace(
        coordinator_state, relations=relations_with_service_mesh
    )
    state_with_service_mesh = dataclasses.replace(state_with_service_mesh, leader=True)

    # WHEN we process any event
    state_out = ctx.run(ctx.on.update_status(), state=state_with_service_mesh)
    # THEN the service mesh labels are correctly distributed to the workers via the Cluster relation
    cluster = state_out.get_relations("my-cluster")
    for relation in cluster:
        labels = json.loads(relation.local_app_data.get("worker_labels", "{}"))
        for key, value in expected_labels.items():
            assert labels[key] == value


def test_coordinator_passes_solution_labels_to_worker(
    coordinator_state: testing.State, coordinator_charm: ops.CharmBase
):
    """Test that the Coordinator passes the solution-level labels to the Workers via the Cluster relation."""
    # GIVEN a coordinator_charm
    ctx = testing.Context(coordinator_charm, meta=coordinator_charm.META)
    expected_labels = {"app.kubernetes.io/part-of": coordinator_charm.META["name"]}

    # AND a coordinator_state that is valid and complete with this unit being the leader
    state = coordinator_state
    state = dataclasses.replace(state, leader=True)

    # WHEN we process any event
    state_out = ctx.run(ctx.on.update_status(), state=state)
    # THEN the solution-level labels are correctly distributed to the workers via the Cluster relation
    cluster = state_out.get_relations("my-cluster")
    for relation in cluster:
        labels = json.loads(relation.local_app_data.get("worker_labels", "{}"))
        for key, value in expected_labels.items():
            assert labels[key] == value


def test_coordinator_creates_and_reconcilies_policy_resource_managers(
    mock_policy_resource_manager,
    coordinator_state: testing.State,
    coordinator_charm: ops.CharmBase,
):
    """Test that the Coordinator creates and calls the reconcile of PolicyResourceManager the right number of times."""
    # GIVEN a coordinator_charm
    ctx = testing.Context(coordinator_charm, meta=coordinator_charm.META)

    # AND a coordinator_state that is valid and includes a populated service mesh relation
    mesh_labels = {"label1": "value1", "label2": "value2"}
    mesh_type = "istio"
    service_mesh_relation = testing.Relation(
        endpoint="my-service-mesh",
        interface="service_mesh",
        remote_app_data={
            "labels": json.dumps(mesh_labels),
            "mesh_type": json.dumps(mesh_type),
        },
    )
    relations_with_service_mesh = [*coordinator_state.relations, service_mesh_relation]
    state_with_service_mesh = dataclasses.replace(
        coordinator_state, relations=relations_with_service_mesh
    )
    state_with_service_mesh = dataclasses.replace(state_with_service_mesh, leader=True)

    # WHEN we process any event
    with ctx(ctx.on.update_status(), state=state_with_service_mesh) as mgr:
        coordinator = mgr.charm.coordinator

        # AND when we reconcile mesh policies
        coordinator._reconcile_mesh_policies()

        # THEN _get_policy_resource_manager is called and reconcile is called
        mock_policy_resource_manager.assert_called_once()
        mock_policy_resource_manager.return_value.reconcile.assert_called_once()


def test_cluster_internal_mesh_policies(
    mock_policy_resource_manager,
    coordinator_state: testing.State,
    coordinator_charm: ops.CharmBase,
):
    """Test that the correct mesh policies are created and passed to reconcile."""
    # GIVEN a coordinator_charm
    ctx = testing.Context(coordinator_charm, meta=coordinator_charm.META)

    # AND a coordinator_state that is valid and includes a populated service mesh relation
    mesh_labels = {"label1": "value1", "label2": "value2"}
    mesh_type = "istio"
    service_mesh_relation = testing.Relation(
        endpoint="my-service-mesh",
        interface="service_mesh",
        remote_app_data={
            "labels": json.dumps(mesh_labels),
            "mesh_type": json.dumps(mesh_type),
        },
    )
    relations_with_service_mesh = [*coordinator_state.relations, service_mesh_relation]
    state_with_service_mesh = dataclasses.replace(
        coordinator_state, relations=relations_with_service_mesh
    )
    state_with_service_mesh = dataclasses.replace(state_with_service_mesh, leader=True)

    # WHEN we process any event
    with ctx(ctx.on.update_status(), state=state_with_service_mesh) as mgr:
        coordinator = mgr.charm.coordinator

        # WHEN we reconcile mesh policies
        coordinator._reconcile_mesh_policies()

        # with the correct mesh policies are passed to reconcile
        reconcile_calls = mock_policy_resource_manager.return_value.reconcile.call_args_list

        # Extract policies from all reconcile calls
        all_policies = []
        for call in reconcile_calls:
            policies = call[0][0]
            all_policies.extend(policies)

        # THEN we should have 7 policies total
        # 1. coordinator to all cluster units
        # 2. reader to all cluster units
        # 3. writer to all cluster units
        # 4. backender to all cluster units
        # 5. reader to coordinator's service
        # 6. writer to coordinator's service
        # 7. backender to coordinator's service
        assert len(all_policies) == 7

        # AND all policies should target the coordinator model
        for policy in all_policies:
            assert policy.target_namespace in [mgr.charm.model.name]
            if policy.target_type == "unit":
                assert policy.target_selector_labels == {"app.kubernetes.io/part-of": "foo-app"}
            if policy.target_type == "app":
                assert policy.target_app_name == "foo-app"

        # AND policies should be from the expected sources
        source_apps = {policy.source_app_name for policy in all_policies}
        expected_source_apps = {"foo-app", "reader", "writer", "backender"}
        assert source_apps == expected_source_apps


def test_mesh_policies_deletion_when_mesh_disconnected(
    mock_policy_resource_manager,
    coordinator_state: testing.State,
    coordinator_charm: ops.CharmBase,
):
    """Test that mesh policies are deleted when service mesh is disconnected."""
    # GIVEN a coordinator_charm
    ctx = testing.Context(coordinator_charm, meta=coordinator_charm.META)

    # AND a coordinator_state without service mesh relation (mesh disconnected)
    state_without_service_mesh = dataclasses.replace(coordinator_state, leader=True)

    # WHEN we process any event
    with ctx(ctx.on.update_status(), state=state_without_service_mesh) as mgr:
        coordinator = mgr.charm.coordinator
        # WHEN we reconcile mesh policies
        coordinator._reconcile_mesh_policies()
        # THEN prm.delete() is called for cleanup
        mock_policy_resource_manager.return_value.delete.assert_called()
        # AND reconcile is not called
        mock_policy_resource_manager.return_value.reconcile.assert_not_called()


def test_reconcile_mesh_policies_calls_update_service_mesh(
    mock_policy_resource_manager,
    coordinator_state: testing.State,
    coordinator_charm: ops.CharmBase,
):
    """Test that _reconcile_mesh_policies calls update_service_mesh to re-push policies.

    This ensures that port changes (e.g. from a TLS toggle switching 443→8080) are
    reflected in the service-mesh relation databag on every reconcile, not only on
    relation-changed events.
    """
    # GIVEN a coordinator_charm
    ctx = testing.Context(coordinator_charm, meta=coordinator_charm.META)

    # AND a coordinator_state that includes a populated service mesh relation
    service_mesh_relation = testing.Relation(
        endpoint="my-service-mesh",
        interface="service_mesh",
        remote_app_data={
            "labels": json.dumps({"label1": "value1"}),
            "mesh_type": json.dumps("istio"),
        },
    )
    relations_with_service_mesh = [*coordinator_state.relations, service_mesh_relation]
    state_with_service_mesh = dataclasses.replace(
        coordinator_state, relations=relations_with_service_mesh
    )
    state_with_service_mesh = dataclasses.replace(state_with_service_mesh, leader=True)

    # WHEN we process any event and reconcile mesh policies
    with ctx(ctx.on.update_status(), state=state_with_service_mesh) as mgr:
        coordinator = mgr.charm.coordinator

        with patch.object(coordinator._mesh, "update_service_mesh") as mock_update:
            coordinator._reconcile_mesh_policies()

            # THEN update_service_mesh is called to re-push policies to the relation databag
            mock_update.assert_called_once()


def test_coordinator_charm_mesh_policies_passed_to_service_mesh_consumer(
    coordinator_state: testing.State,
):
    """Test that charm_mesh_policies are properly passed to ServiceMeshConsumer."""
    from charmlibs.interfaces.service_mesh import AppPolicy, Endpoint, UnitPolicy

    # Create custom charm mesh policies
    charm_app_policy = AppPolicy(
        relation="custom-relation",
        endpoints=[
            Endpoint(
                ports=[8080],
            )
        ],
    )

    charm_unit_policy = UnitPolicy(
        relation="custom-relation",
        ports=[8080, 9090],
    )

    charm_policies = [charm_app_policy, charm_unit_policy]

    class MyCoordinatorWithPolicies(ops.CharmBase):
        META = {
            "name": "foo-app",
            "requires": {
                "my-certificates": {"interface": "certificates"},
                "my-cluster": {"interface": "cluster"},
                "my-logging": {"interface": "loki_push_api"},
                "my-charm-tracing": {"interface": "tracing", "limit": 1},
                "my-workload-tracing": {"interface": "tracing", "limit": 1},
                "my-s3": {"interface": "s3"},
                "my-ds-exchange-require": {"interface": "grafana_datasource_exchange"},
                "my-service-mesh": {"interface": "service_mesh", "limit": 1},
                "my-service-mesh-require-cmr-mesh": {"interface": "cross_model_mesh"},
            },
            "provides": {
                "my-dashboards": {"interface": "grafana_dashboard"},
                "my-metrics": {"interface": "prometheus_scrape"},
                "my-ds-exchange-provide": {"interface": "grafana_datasource_exchange"},
                "my-service-mesh-provide-cmr-mesh": {"interface": "cross_model_mesh"},
            },
            "peers": {
                "my-peers": {
                    "interface": "coordinated_workers_peers",
                },
            },
            "containers": {
                "nginx": {"type": "oci-image"},
                "nginx-prometheus-exporter": {"type": "oci-image"},
            },
        }

        def __init__(self, framework: ops.Framework):
            super().__init__(framework)
            self.coordinator = Coordinator(
                charm=self,
                roles_config=ClusterRolesConfig(
                    roles={"all", "read", "write", "backend"},
                    meta_roles={"all": {"all", "read", "write", "backend"}},
                    minimal_deployment={"read", "write", "backend"},
                ),
                external_url="https://foo.example.com",
                worker_metrics_port=123,
                endpoints={
                    "certificates": "my-certificates",
                    "cluster": "my-cluster",
                    "grafana-dashboards": "my-dashboards",
                    "logging": "my-logging",
                    "metrics": "my-metrics",
                    "charm-tracing": "my-charm-tracing",
                    "workload-tracing": "my-workload-tracing",
                    "s3": "my-s3",
                    "send-datasource": "my-ds-exchange-provide",
                    "receive-datasource": "my-ds-exchange-require",
                    "catalogue": None,
                    "service-mesh": "my-service-mesh",
                    "service-mesh-provide-cmr-mesh": "my-service-mesh-provide-cmr-mesh",
                    "service-mesh-require-cmr-mesh": "my-service-mesh-require-cmr-mesh",
                },
                nginx_config=NginxConfig("localhost", [], {}),
                workers_config=lambda coordinator: (
                    f"workers configuration for {coordinator._charm.meta.name}"
                ),
                worker_ports=None,
                charm_mesh_policies=charm_policies,  # Pass custom policies here
                peer_relation="my-peers",
            )

    # Test with ServiceMesh relation present
    ctx = testing.Context(MyCoordinatorWithPolicies, meta=MyCoordinatorWithPolicies.META)

    service_mesh_relation = testing.Relation(
        endpoint="my-service-mesh",
        interface="service_mesh",
        remote_app_data={
            "labels": json.dumps({"label1": "value1"}),
            "mesh_type": json.dumps("istio"),
        },
    )

    # Replace the default "peers" peer relation with "my-peers" to match this charm's META
    relations_without_default_peer = [
        r
        for r in coordinator_state.relations
        if not (isinstance(r, testing.PeerRelation) and r.endpoint == "peers")
    ]
    relations = [
        *relations_without_default_peer,
        service_mesh_relation,
        testing.PeerRelation(endpoint="my-peers"),
    ]
    state = dataclasses.replace(coordinator_state, relations=relations, leader=True)

    with patch("coordinated_workers.service_mesh.ServiceMeshConsumer") as mock_mesh_consumer:
        ctx.run(ctx.on.update_status(), state=state)

        # Verify ServiceMeshConsumer was called with the combined policies
        mock_mesh_consumer.assert_called_once()
        call_args = mock_mesh_consumer.call_args

        # Check that policies parameter includes our custom policies
        policies_arg = call_args[1]["policies"]
        assert (
            len(policies_arg) == 3
        )  # Should have both custom policies and the default metrics policy
        assert charm_app_policy in policies_arg
        assert charm_unit_policy in policies_arg


@pytest.mark.parametrize(
    ("event_name", "expected_calls"),
    [("pebble_check_failed", 0), ("stop", 0), ("update_status", 1)],
)
def test_coordinator_reconcile_event_filter(
    event_name,
    expected_calls,
    coordinator_charm,
    coordinator_state,
    nginx_container,
    exporter_container,
):
    # Test that check failures and shutdown do not trigger reconciliation.
    # Normal lifecycle events must still reconcile.
    # See https://github.com/canonical/cos-coordinated-workers/issues/159

    # Match the no-argument reconcile signature so observe_events wraps the handler.
    # Otherwise ops looks up the spy by its own name rather than "_reconcile".
    reconcile_calls = []

    def tracking_reconcile(self):
        reconcile_calls.append(self)

    with patch.object(Coordinator, "_reconcile", tracking_reconcile):
        ctx = testing.Context(coordinator_charm, meta=coordinator_charm.META)
        check_info = testing.CheckInfo(
            "ready", level=ops.pebble.CheckLevel.UNSET, status=ops.pebble.CheckStatus.DOWN
        )
        # Scenario requires the check to exist in both check_infos and the pebble plan,
        # with matching level, startup and threshold fields.
        check_layer = ops.pebble.Layer(
            {
                "checks": {
                    "ready": {
                        "override": "replace",
                        "startup": "enabled",
                        "threshold": 3,
                        "http": {"url": "http://localhost/ready"},
                    }
                }
            }
        )
        nginx_with_check = dataclasses.replace(
            nginx_container,
            layers={"base": check_layer},
            check_infos=frozenset({check_info}),
        )
        state = dataclasses.replace(
            coordinator_state,
            containers={
                nginx_with_check if c.name == "nginx" else c for c in coordinator_state.containers
            },
        )
        event = (
            ctx.on.pebble_check_failed(nginx_with_check, check_info)
            if event_name == "pebble_check_failed"
            else getattr(ctx.on, event_name)()
        )
        ctx.run(event, state)

    assert len(reconcile_calls) == expected_calls


def test_nginx_config_preserves_client_max_body_size(
    coordinator_state: testing.State,
    coordinator_charm: ops.CharmBase,
):
    # Test that a custom client_max_body_size set by the charm survives the nginx config
    # rebuild that _reconcile performs to inject the worker telemetry configuration.

    # GIVEN a coordinator charm
    ctx = testing.Context(coordinator_charm, meta=coordinator_charm.META)

    # WHEN the coordinator rebuilds the nginx config with a custom client_max_body_size
    with ctx(ctx.on.update_status(), state=coordinator_state) as mgr:
        charm: coordinator_charm = mgr.charm
        charm.coordinator._charm_nginx_config = NginxConfig(
            "localhost", [], {}, client_max_body_size="10m"
        )
        nginx_config_obj = charm.coordinator._build_nginx_config()

        # THEN the rebuilt config preserves the custom value
        assert nginx_config_obj._client_max_body_size == "10m"

        # AND the rendered nginx config contains the directive
        rendered_config = nginx_config_obj.get_config(
            charm.coordinator._upstreams_to_addresses, listen_tls=False
        )
        assert "client_max_body_size 10m;" in rendered_config
