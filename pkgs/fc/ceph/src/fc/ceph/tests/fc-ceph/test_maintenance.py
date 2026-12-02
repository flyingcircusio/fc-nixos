import socket
import subprocess
import time
import json
from unittest import mock
from subprocess import CalledProcessError

import pytest

# taken from a live nautilus cluster: `ceph --format=json-pretty health detail`
CEPH_HEALTH_NOUP_DATA = json.loads("""
{
    "checks": {
        "OSD_FLAGS": {
            "severity": "HEALTH_WARN",
            "summary": {
                "message": "3 OSDs or CRUSH {nodes, device-classes} have {NOUP,NODOWN,NOIN,NOOUT} flags set"
            },
            "detail": [
                {
                    "message": "osd.13 has flags noup"
                },
                {
                    "message": "osd.14 has flags noup"
                },
                {
                    "message": "osd.27 has flags noup"
                }
            ]
        }
    },
    "status": "HEALTH_WARN"
}
""")


@pytest.fixture
def myhostname(monkeypatch):
    monkeypatch.setattr(socket, "gethostname", lambda: "myhostname")


@pytest.fixture
def nosleep(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda x: None)


@pytest.fixture
def rbdcalls(monkeypatch):
    rbdcalls = mock.Mock()
    monkeypatch.setattr("fc.ceph.util.run.rbd", rbdcalls)
    return rbdcalls


@pytest.fixture
def rbdjsoncalls(monkeypatch):
    rbdjsoncalls = mock.Mock()
    monkeypatch.setattr("fc.ceph.util.run.json.rbd", rbdjsoncalls)
    return rbdjsoncalls


@pytest.fixture
def ceph_json_calls(monkeypatch):
    ceph_json_calls = mock.Mock()
    monkeypatch.setattr("fc.ceph.util.run.json.ceph", ceph_json_calls)
    return ceph_json_calls


@pytest.fixture
def ceph_calls(monkeypatch):
    ceph_calls = mock.Mock()
    ceph_calls.return_value = ""
    monkeypatch.setattr("fc.ceph.util.run.ceph", ceph_calls)
    return ceph_calls


def test_successful_maintenance_cycle(
    ceph_json_calls,
    ceph_calls,
    rbdcalls,
    rbdjsoncalls,
    maintenance_manager,
    myhostname,
    nosleep,
    monkeypatch,
):
    monkeypatch.setattr("fc.ceph.maintenance.noup_workaround.run", lambda: 0)
    maintenance_task = maintenance_manager.MaintenanceTasks()

    rbdjsoncalls.side_effect = [
        # enter
        # rbd --format json lock list rbd/.maintenance
        [],
        # leave
        # rbd --format json lock list rbd/.maintenance
        [{"id": "myhostname", "locker": "client.12345"}],
    ]
    rbdcalls.side_effect = [
        # enter
        # rbd lock add rbd/.maintenance myhostname
        "",
        # leave
        # rbd lock remove rbd/.maintenance myhostname client.12345
        "",
    ]

    ceph_json_calls.side_effect = [
        {"status": "HEALTH_OK"},
        # osd tree
        {
            "nodes": [
                {"name": "myhostname", "type": "host", "children": [14]},
                {
                    "name": "myhostname-ssd",
                    "type": "host",
                    "children": [27, 13],
                },
            ]
        },
        # osd tree
        {
            "nodes": [
                {"name": "myhostname", "type": "host", "children": [14]},
                {
                    "name": "myhostname-ssd",
                    "type": "host",
                    "children": [27, 13],
                },
            ]
        },
        # health detail
        CEPH_HEALTH_NOUP_DATA,
    ]

    # (un)set-group and down commands

    maintenance_task.enter()
    maintenance_task.leave()

    assert ceph_json_calls.call_count == 4
    assert ceph_calls.call_count == 5
    assert rbdjsoncalls.call_count == 2
    assert rbdcalls.call_count == 2

    ceph_calls.assert_has_calls(
        [
            mock.call("osd", "set-group", "noup", "13", "14", "27"),
            mock.call("osd", "down", "13", "14", "27"),
            mock.call("osd", "unset-group", "noup", "13"),
            mock.call("osd", "unset-group", "noup", "14"),
            mock.call("osd", "unset-group", "noup", "27"),
        ]
    )


def test_maintenance_enter_lock_timeout_causes_leave(
    rbdcalls,
    rbdjsoncalls,
    myhostname,
    ceph_calls,
    ceph_json_calls,
    maintenance_manager,
):
    maintenance_task = maintenance_manager.MaintenanceTasks()

    rbdjsoncalls.side_effect = [
        # enter
        # rbd --format json lock list rbd/.maintenance
        [{"id": "notmyhostname", "locker": "client.12345"}],
        # rbd --format json lock list rbd/.maintenance
        [{"id": "notmyhostname", "locker": "client.12345"}],
    ]
    rbdcalls.side_effect = [
        # enter
        # rbd lock add rbd/.maintenance hostname
        subprocess.TimeoutExpired("rbd lock add rbd/.maintenance hostname", 30),
        # leave
        # noop, lock not held
    ]

    ceph_json_calls.side_effect = [
        # osd tree
        {"nodes": []},
        # health detail
        {},
    ]

    with pytest.raises(SystemExit, match="75"):
        maintenance_task.enter()

    rbdjsoncalls.assert_has_calls(
        [
            mock.call("lock", "list", "rbd/.maintenance", timeout=30),
            mock.call("lock", "list", "rbd/.maintenance", timeout=30),
        ]
    )
    rbdcalls.assert_has_calls(
        [mock.call("lock", "add", "rbd/.maintenance", "myhostname", timeout=30)]
    )


def test_lockimage_created_on_enter(
    rbdcalls,
    rbdjsoncalls,
    myhostname,
    ceph_calls,
    ceph_json_calls,
    maintenance_manager,
):
    maintenance_task = maintenance_manager.MaintenanceTasks()

    # Image gets created on `enter` path
    rbdjsoncalls.side_effect = [
        # enter
        # rbd --format json lock list rbd/.maintenance
        subprocess.CalledProcessError(1, "lock list rbd/.maintenance")
    ]
    rbdcalls.side_effect = [
        # enter
        # rbd create --size 1 rbd/.maintenance
        "",
        # rbd lock add rbd/.maintenance myhostname
        "",
    ]
    rbdcalls.return_value = ""

    ceph_json_calls.side_effect = [
        {"status": "HEALTH_OK"},
        # osd tree
        {"nodes": []},
    ]

    maintenance_task.enter()

    rbdjsoncalls.assert_has_calls(
        [mock.call("lock", "list", "rbd/.maintenance", timeout=30)]
    )
    rbdcalls.assert_has_calls(
        [
            mock.call("create", "--size", "1", "rbd/.maintenance"),
            mock.call(
                "lock", "add", "rbd/.maintenance", "myhostname", timeout=30
            ),
        ]
    )


def test_lockimage_created_on_leave(
    rbdcalls,
    rbdjsoncalls,
    myhostname,
    ceph_calls,
    ceph_json_calls,
    maintenance_manager,
):
    maintenance_task = maintenance_manager.MaintenanceTasks()

    # Image gets created on `enter` path
    rbdjsoncalls.side_effect = [
        # enter
        # rbd --format json lock list rbd/.maintenance
        subprocess.CalledProcessError(1, "lock list rbd/.maintenance")
    ]
    rbdcalls.side_effect = [
        # enter
        # rbd create --size 1 rbd/.maintenance
        "",
        # rbd lock add rbd/.maintenance myhostname
        "",
    ]
    rbdcalls.return_value = ""
    ceph_json_calls.side_effect = [
        # osd tree
        {"nodes": []},
        # health detail
        {},
    ]

    maintenance_task.leave()

    rbdcalls.assert_has_calls(
        [mock.call("create", "--size", "1", "rbd/.maintenance")]
    )


def test_tempfail_when_another_lockholder(
    rbdcalls, rbdjsoncalls, myhostname, maintenance_manager
):
    maintenance_task = maintenance_manager.MaintenanceTasks()

    rbdjsoncalls.side_effect = [
        # enter
        # rbd --format json lock list rbd/.maintenance
        [{"id": "notmyhostname", "locker": "client.12345"}],
    ]
    rbdcalls.side_effect = [
        # enter
        # rbd lock add rbd/.maintenance hostname
        subprocess.CalledProcessError(1, "lock add rbd/.maintenance hostname"),
    ]

    with pytest.raises(SystemExit, match="75"):
        maintenance_task.enter()

    assert rbdcalls.call_count == 1
    assert rbdjsoncalls.call_count == 1

    rbdjsoncalls.assert_has_calls(
        [
            mock.call("lock", "list", "rbd/.maintenance", timeout=30),
        ]
    )
    rbdcalls.assert_has_calls(
        [mock.call("lock", "add", "rbd/.maintenance", "myhostname", timeout=30)]
    )


def test_postpone_and_leave_when_unclean(
    rbdcalls,
    rbdjsoncalls,
    myhostname,
    ceph_calls,
    ceph_json_calls,
    maintenance_manager,
    monkeypatch,
):
    monkeypatch.setattr("fc.ceph.maintenance.noup_workaround.run", lambda: 0)
    maintenance_task = maintenance_manager.MaintenanceTasks()

    rbdjsoncalls.side_effect = [
        # enter
        # rbd --format json lock list rbd/.maintenance
        [],
        # leave
        # rbd --format json lock list rbd/.maintenance
        [{"id": "myhostname", "locker": "client.12345"}],
    ]
    rbdcalls.side_effect = [
        # enter
        # rbd lock add rbd/.maintenance myhostname
        "",
        # leave
        # rbd lock remove rbd/.maintenance myhostname client.12345
        "",
    ]

    ceph_json_calls.side_effect = [
        {"status": "HEALTH_ERR"},
        # osd tree
        {
            "nodes": [
                {"name": "myhostname", "type": "host", "children": [14]},
                {
                    "name": "myhostname-ssd",
                    "type": "host",
                    "children": [27, 13],
                },
            ]
        },
        # health detail
        CEPH_HEALTH_NOUP_DATA,
    ]

    with pytest.raises(SystemExit, match="69"):
        maintenance_task.enter()

    assert ceph_json_calls.call_count == 3
    rbdjsoncalls.assert_has_calls(
        [
            mock.call("lock", "list", "rbd/.maintenance", timeout=30),
            mock.call("lock", "list", "rbd/.maintenance", timeout=30),
        ]
    )
    # fmt: off
    rbdcalls.assert_has_calls(
        [
            mock.call("lock", "add", "rbd/.maintenance", "myhostname", timeout=30),
            mock.call("lock", "remove", "rbd/.maintenance", "myhostname", "client.12345", timeout=30),
        ]
    )
    # fmt: on
    ceph_calls.assert_has_calls(
        [
            # particularly important to ensure the health warnings can clear up for the next attempt
            mock.call("osd", "unset-group", "noup", "13"),
            mock.call("osd", "unset-group", "noup", "14"),
            mock.call("osd", "unset-group", "noup", "27"),
        ]
    )


def test_leave_unlock_timeout_retries(
    rbdcalls,
    rbdjsoncalls,
    myhostname,
    ceph_json_calls,
    ceph_calls,
    nosleep,
    maintenance_manager,
):
    maintenance_task = maintenance_manager.MaintenanceTasks()

    rbdjsoncalls.side_effect = 5 * [
        # rbd --format json lock list rbd/.maintenance
        [{"id": "myhostname", "locker": "client.12345"}]
    ]
    rbdcalls.side_effect = 4 * [
        # rbd lock remove rbd/.maintenance myhostname client.12345 (timeout=30)
        subprocess.TimeoutExpired(
            "rbd lock remove rbd/.maintenance myhostname client.12345", 30
        ),
    ] + [
        # successful unlock
        ""
    ]

    ceph_json_calls.side_effect = [
        # osd tree
        {"nodes": []},
        # health detail
        {},
    ]

    maintenance_task.leave()

    rbdjsoncalls.assert_has_calls(
        5 * [mock.call("lock", "list", "rbd/.maintenance", timeout=30)]
    )
    # fmt: off
    rbdcalls.assert_has_calls(
        5
        * [
            mock.call("lock", "remove", "rbd/.maintenance", "myhostname", "client.12345", timeout=30)
        ]
    )
    # fmt: on

    assert rbdjsoncalls.call_count == 5
    assert rbdcalls.call_count == 5


def test_leave_filter_noup_exception_stay_locked(
    rbdcalls,
    rbdjsoncalls,
    ceph_calls,
    ceph_json_calls,
    nosleep,
    maintenance_manager,
):
    """If an exception during `filter_noup_osds` appears, the maintenance image
    stays locked and the exception bubbles up."""
    maintenance_task = maintenance_manager.MaintenanceTasks()

    rbdcalls.side_effect = []
    rbdjsoncalls.side_effect = []

    ceph_json_calls.side_effect = [
        # osd tree
        {"nodes": []},
        # health detail
        CalledProcessError("foo", cmd="ceph --format=json health detail"),
    ]

    with pytest.raises(CalledProcessError):
        maintenance_task.leave()

    assert rbdcalls.call_count == 0
    assert rbdjsoncalls.call_count == 0


def test_leave_unlock_timeout_retries_exceeded(
    rbdcalls,
    rbdjsoncalls,
    myhostname,
    ceph_calls,
    ceph_json_calls,
    nosleep,
    maintenance_manager,
):
    maintenance_task = maintenance_manager.MaintenanceTasks()

    rbdjsoncalls.side_effect = 5 * [
        # rbd --format json lock list rbd/.maintenance
        [{"id": "myhostname", "locker": "client.12345"}]
    ]
    rbdcalls.side_effect = 5 * [
        # rbd lock remove rbd/.maintenance myhostname client.12345 (timeout=30)
        subprocess.TimeoutExpired(
            "rbd lock remove rbd/.maintenance myhostname client.12345", 30
        ),
    ]

    ceph_json_calls.side_effect = [
        # osd tree
        {"nodes": []},
        # health detail
        {},
    ]

    with pytest.raises(subprocess.TimeoutExpired):
        maintenance_task.leave()

    rbdjsoncalls.assert_has_calls(
        5 * [mock.call("lock", "list", "rbd/.maintenance", timeout=30)]
    )
    # fmt: off
    rbdcalls.assert_has_calls(
        5
        * [
            mock.call("lock", "remove", "rbd/.maintenance", "myhostname", "client.12345", timeout=30)
        ]
    )
    # fmt: on

    assert rbdjsoncalls.call_count == 5
    assert rbdcalls.call_count == 5


def test_lockimage_check_timeout(
    rbdcalls, rbdjsoncalls, ceph_calls, ceph_json_calls, maintenance_manager
):
    maintenance_task = maintenance_manager.MaintenanceTasks()

    rbdjsoncalls.side_effect = [
        # enter
        # rbd --format json lock list rbd/.maintenance
        subprocess.TimeoutExpired(
            "rbd --format json lock list rbd/.maintenance", 30
        ),
        # for simplicity, assure that unlock attempts do not time out
        # leave
        [],
    ]
    # assume that the image is not already locked when unlocking, so
    # we skip calling rbd.
    rbdcalls.side_effect = []

    ceph_json_calls.side_effect = [
        # osd tree
        {"nodes": []},
        # health detail
        {},
    ]

    with pytest.raises(SystemExit, match="75"):
        maintenance_task.enter()

    rbdjsoncalls.assert_has_calls(
        [
            mock.call("lock", "list", "rbd/.maintenance", timeout=30),
            mock.call("lock", "list", "rbd/.maintenance", timeout=30),
        ]
    )

    assert rbdjsoncalls.call_count == 2
    assert rbdcalls.call_count == 0


def test_check_cluster_maintenance(maintenance_manager):
    maintenance_task = maintenance_manager.MaintenanceTasks()

    assert maintenance_task.check_cluster_maintenance(
        {
            "status": "HEALTH_OK",
        }
    )

    # some warnings can be ignored
    assert maintenance_task.check_cluster_maintenance(
        {
            "status": "HEALTH_WARN",
            "checks": {
                "PG_NOT_DEEP_SCRUBBED": "foo",
                "PG_NOT_SCRUBBED": "bar",
                "LARGE_OMAP_OBJECTS": "baz",
                "MANY_OBJECTS_PER_PG": "baozi",
            },
        }
    )

    # but some cannot
    assert not maintenance_task.check_cluster_maintenance(
        {
            "status": "HEALTH_WARN",
            "checks": {
                "PG_NOT_DEEP_SCRUBBED": "foo",
                "PG_NOT_SCRUBBED": "bar",
                "OSDMAP_FLAGS": {
                    "severity": "HEALTH_WARN",
                    "summary": {"message": "noout flag(s) set"},
                },
            },
        }
    )

    # and health errors always block maintenance
    assert not maintenance_task.check_cluster_maintenance(
        {
            "status": "HEALTH_ERR",
            "checks": {
                "PG_NOT_SCRUBBED": "bar",
            },
        }
    )


def test_filter_noup_osds_has_matching_noup(
    ceph_json_calls, maintenance_manager_legacy
):
    ceph_json_calls.side_effect = [CEPH_HEALTH_NOUP_DATA, CEPH_HEALTH_NOUP_DATA]
    expected = set(("13", "14", "27"))
    assert maintenance_manager_legacy.filter_noup_osds(expected) == expected
    assert (
        maintenance_manager_legacy.filter_noup_osds(expected | set("5"))
        == expected
    )


def test_filter_noup_osds_has_mismatching_noup(
    ceph_json_calls, maintenance_manager_legacy
):
    ceph_json_calls.side_effect = [CEPH_HEALTH_NOUP_DATA]
    assert (
        maintenance_manager_legacy.filter_noup_osds(set(("21", "22", "23")))
        == set()
    )


def test_filter_noup_osds_empty(ceph_json_calls, maintenance_manager_legacy):
    ceph_json_calls.side_effect = [{}]
    assert (
        maintenance_manager_legacy.filter_noup_osds(set(("13", "14", "27")))
        == set()
    )


def test_filter_noup_osds_runtime_exception(
    ceph_json_calls, maintenance_manager_legacy
):
    ceph_json_calls.side_effect = [
        CalledProcessError("foo", cmd="ceph --format=json health detail")
    ]
    with pytest.raises(CalledProcessError):
        maintenance_manager_legacy.filter_noup_osds(set(("6", "8", "13")))
